"""REST endpoints for customers, items, concurrent-safe orders, shipments, and audit logs."""

from pathlib import Path

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.database import get_db
from app.models import (
    BusinessOrderLog,
    Customer,
    Item,
    SalesOrderHeader,
    SalesOrderLine,
    Shipment,
)
from app.schemas import (
    BurstTestResponse,
    BusinessLogCreate,
    BusinessLogOut,
    CustomerMatchRequest,
    CustomerMatchResponse,
    CustomerOut,
    ItemOut,
    LogResolveRequest,
    LogRetryResponse,
    OrderCreateRequest,
    OrderLineCreate,
    OrderOut,
    ShipmentOrderOut,
    ShipmentOut,
)
from app.services.customer_matcher import match_customer
from app.services.exception_rules import (
    FLAG_999,
    FLAG_OBSOLETE,
    FLAG_RUSH,
    FLAG_RX,
    FLAG_SUPERSEDED,
    FLAG_SUPPLEMENTAL,
    add_flagged_sku,
    format_exception_comments,
    is_999_sku,
    ordered_exception_flags,
)
from app.services.order_service import (
    approve_manual_review_log_transactional,
    approve_rx_shipment_transactional,
    create_order_transactional,
    create_shipment_transactional,
)

router = APIRouter(prefix="/api", tags=["Order & Warehouse API"])


@router.post("/customers/match", response_model=CustomerMatchResponse)
async def fuzzy_match_customer(
    payload: CustomerMatchRequest, db: AsyncSession = Depends(get_db)
) -> CustomerMatchResponse:
    """Resolve Bill-To / Ship-To customer using normalized RapidFuzz address matching."""
    return await match_customer(
        db,
        name=payload.name,
        address=payload.address,
        city=payload.city,
        state=payload.state,
        zip_code=payload.zip_code,
    )


@router.get("/customers/{customer_no}", response_model=CustomerOut)
async def get_customer(
    customer_no: int, db: AsyncSession = Depends(get_db)
) -> Customer:
    """Verify and return customer master record."""
    customer = await db.get(Customer, customer_no)
    if customer is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Customer {customer_no} not found",
        )
    return customer


@router.get("/items/{item_id}", response_model=ItemOut)
async def get_item(item_id: int, db: AsyncSession = Depends(get_db)) -> Item:
    """Check item lifecycle state, default warehouse code, and current stock."""
    item = await db.get(Item, item_id)
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Item {item_id} not found",
        )
    return item


@router.post("/orders", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
async def create_order(
    payload: OrderCreateRequest, db: AsyncSession = Depends(get_db)
) -> SalesOrderHeader:
    """Create a sales order using PostgreSQL row-level locking on inventory."""
    return await create_order_transactional(db, payload)


@router.get("/orders", response_model=list[OrderOut])
async def list_orders(
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> list[SalesOrderHeader]:
    """List recent sales orders with their line items, customer, and shipments."""
    stmt = (
        select(SalesOrderHeader)
        .options(
            selectinload(SalesOrderHeader.customer),
            selectinload(SalesOrderHeader.lines).selectinload(SalesOrderLine.item),
            selectinload(SalesOrderHeader.shipments),
        )
        .order_by(SalesOrderHeader.order_date.desc())
        .limit(limit)
    )
    return list((await db.execute(stmt)).scalars().all())


@router.get("/orders/{so_number}", response_model=OrderOut)
async def get_order(so_number: str, db: AsyncSession = Depends(get_db)) -> SalesOrderHeader:
    """Fetch a single sales order with customer details, lines, and shipments."""
    stmt = (
        select(SalesOrderHeader)
        .options(
            selectinload(SalesOrderHeader.customer),
            selectinload(SalesOrderHeader.lines).selectinload(SalesOrderLine.item),
            selectinload(SalesOrderHeader.shipments),
        )
        .where(SalesOrderHeader.so_number == so_number)
    )
    order = (await db.execute(stmt)).scalar_one_or_none()
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sales order {so_number} not found",
        )
    return order


@router.post(
    "/shipments/{so_number}",
    response_model=ShipmentOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_shipment(
    so_number: str, db: AsyncSession = Depends(get_db)
) -> Shipment:
    """Reserve items, generate a shipment record, and update sales order status."""
    return await create_shipment_transactional(db, so_number)


@router.post("/shipments/{so_number}/approve", response_model=ShipmentOut)
async def approve_shipment(
    so_number: str, db: AsyncSession = Depends(get_db)
) -> Shipment:
    """Approve an ON_HOLD_RX order and release its shipment to SHIPPED."""
    return await approve_rx_shipment_transactional(db, so_number)


@router.get("/shipments", response_model=list[ShipmentOut])
async def list_shipments(
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> list[Shipment]:
    """List recent shipments."""
    stmt = select(Shipment).order_by(Shipment.created_at.desc()).limit(limit)
    return list((await db.execute(stmt)).scalars().all())


@router.get("/shipments/orders", response_model=list[ShipmentOrderOut])
async def list_shipment_orders(
    limit: int = Query(default=100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
) -> list[ShipmentOrderOut]:
    """List all shipments joined with their Sales Order and Customer summary details."""
    stmt = (
        select(Shipment)
        .options(
            selectinload(Shipment.header).selectinload(SalesOrderHeader.customer)
        )
        .order_by(Shipment.created_at.desc())
        .limit(limit)
    )
    shipments = list((await db.execute(stmt)).scalars().all())
    results: list[ShipmentOrderOut] = []
    for shp in shipments:
        hdr = shp.header
        cust = hdr.customer if hdr is not None else None
        results.append(
            ShipmentOrderOut(
                shipment_id=shp.shipment_id,
                so_number=shp.so_number,
                warehouse_code=shp.warehouse_code,
                shipping_address=shp.shipping_address,
                shipment_status=shp.shipment_status,
                created_at=shp.created_at,
                po_number=hdr.po_number if hdr else None,
                invoice_number=hdr.invoice_number if hdr else None,
                order_status=hdr.status if hdr else None,
                customer_no=hdr.customer_no if hdr else None,
                customer_name=cust.customer_name if cust else None,
                has_rx_items=bool(hdr.has_rx_items) if hdr else False,
                exception_flags=list(hdr.exception_flags or []) if hdr else [],
                total_amount=hdr.total_amount if hdr else None,
            )
        )
    return results


@router.post(
    "/logs",
    response_model=BusinessLogOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_business_log(
    payload: BusinessLogCreate, db: AsyncSession = Depends(get_db)
) -> BusinessOrderLog:
    """Write a high-level business audit entry to business_order_logs."""
    async with db.begin():
        entry = BusinessOrderLog(**payload.model_dump())
        db.add(entry)
    await db.refresh(entry)
    return entry


@router.get("/logs", response_model=list[BusinessLogOut])
async def list_business_logs(
    processing_status: str | None = Query(default=None),
    email_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
) -> list[BusinessLogOut]:
    """Retrieve business audit entries (SharePoint-style tracker) with live SO status."""
    stmt = (
        select(BusinessOrderLog, SalesOrderHeader.status)
        .outerjoin(
            SalesOrderHeader, BusinessOrderLog.so_number == SalesOrderHeader.so_number
        )
        .order_by(BusinessOrderLog.created_at.desc(), BusinessOrderLog.log_id.desc())
    )
    if processing_status:
        stmt = stmt.where(BusinessOrderLog.processing_status == processing_status)
    if email_id:
        stmt = stmt.where(BusinessOrderLog.email_id == email_id)
    stmt = stmt.limit(limit)
    rows = (await db.execute(stmt)).all()
    results: list[BusinessLogOut] = []
    for log_entry, so_status in rows:
        out = BusinessLogOut.model_validate(log_entry)
        out.order_status = so_status
        out.has_retry_payload = bool(
            log_entry.raw_email_event or log_entry.pending_order_payload
        )
        results.append(out)
    return results


@router.post("/logs/{log_id}/resolve", response_model=BusinessLogOut)
async def resolve_manual_review_log(
    log_id: int,
    body: LogResolveRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> BusinessLogOut:
    """Approve a MANUAL_REVIEW log, creating SO + Shipment for non-obsolete items."""
    entry = await approve_manual_review_log_transactional(
        db,
        log_id,
        override_customer_no=body.customer_no if body else None,
    )
    out = BusinessLogOut.model_validate(entry)
    out.has_retry_payload = bool(
        entry.raw_email_event or entry.pending_order_payload
    )
    if entry.so_number:
        order = await db.get(SalesOrderHeader, entry.so_number)
        out.order_status = order.status if order else None
    return out


@router.delete("/logs/{log_id}")
async def delete_business_log(
    log_id: int, db: AsyncSession = Depends(get_db)
) -> dict[str, int | str]:
    """Delete only the business_order_logs row without affecting shipments or sales orders."""
    async with db.begin():
        entry = await db.get(BusinessOrderLog, log_id)
        if entry is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Business log {log_id} not found",
            )
        await db.delete(entry)
    return {"status": "deleted", "log_id": log_id}


@router.post("/logs/{log_id}/retry", response_model=LogRetryResponse)
async def retry_business_log(
    log_id: int, db: AsyncSession = Depends(get_db)
) -> LogRetryResponse:
    """Retry a failed or review transaction via Redis pipeline or stored order payload."""
    entry = await db.get(BusinessOrderLog, log_id)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Business log {log_id} not found",
        )

    entry_email_id = entry.email_id
    entry_so_number = entry.so_number
    entry_customer_no = entry.customer_no
    entry_invoice_number = entry.invoice_number
    entry_po_number = entry.po_number
    entry_source_attachment = entry.source_attachment
    entry_flags = list(entry.exception_flags or [])
    entry_raw_email = dict(entry.raw_email_event) if entry.raw_email_event else None
    entry_pending = dict(entry.pending_order_payload) if entry.pending_order_payload else None

    if entry_so_number:
        existing_shp = (
            await db.execute(
                select(Shipment).where(Shipment.so_number == entry_so_number)
            )
        ).scalar_one_or_none()
        if existing_shp is not None and existing_shp.shipment_status == "SHIPPED":
            return LogRetryResponse(
                log_id=log_id,
                status="already_shipped",
                mode="noop",
                detail=f"Order {entry_so_number} is already shipped as {existing_shp.shipment_id}.",
                so_number=entry_so_number,
            )

    # Prefer full live Redis re-ingestion when raw_email_event is stored and Redis is reachable
    if entry_raw_email:
        from agents.bus import CHANNEL_INVOICE_RECEIVED, RedisEventBus

        settings = get_settings()
        bus = RedisEventBus(settings.redis_url)
        try:
            await bus.ping()
            replay_payload = dict(entry_raw_email)
            replay_payload["force_reprocess"] = True
            await bus.publish(CHANNEL_INVOICE_RECEIVED, replay_payload)
            return LogRetryResponse(
                log_id=log_id,
                status="dispatched",
                mode="redis",
                detail=f"Re-published {entry_email_id} to {CHANNEL_INVOICE_RECEIVED}.",
                so_number=entry_so_number,
            )
        except Exception:
            pass
        finally:
            await bus.close()

    # Fallback / offline DB re-evaluation from pending_order_payload
    pending = entry_pending
    if not pending or not pending.get("items"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="No stored email or order payload available to retry this transaction.",
        )

    raw_items = list(pending.get("items") or [])
    flagged_map: dict[str, list[str]] = {}
    is_rush = FLAG_RUSH in (pending.get("exception_flags") or entry_flags)
    valid_lines: list[OrderLineCreate] = []
    missing_skus: list[str] = []

    for line in raw_items:
        raw_iid = line.get("item_id")
        if raw_iid is None:
            missing_skus.append("MISSING_ID")
            continue
        iid = int(raw_iid)
        qty = int(line.get("quantity") or 1)
        item = await db.get(Item, iid)
        if item is None:
            missing_skus.append(str(iid))
            continue

        active_item = item
        if item.is_superseded and item.superseded_items:
            rep = await db.get(Item, item.superseded_items)
            if rep is not None:
                add_flagged_sku(flagged_map, FLAG_SUPERSEDED, f"{item.item_id}->{rep.item_id}")
                active_item = rep

        lifecycle = active_item.product_lifecycle_state_id.strip().upper()
        if active_item.is_obsolete or lifecycle in {"OBSOLETE", "DISCONTINUED"}:
            add_flagged_sku(flagged_map, FLAG_OBSOLETE, str(active_item.item_id))
            continue
        if active_item.is_rx or "(RX)" in active_item.item_description.upper():
            add_flagged_sku(flagged_map, FLAG_RX, str(active_item.item_id))
        if is_999_sku(active_item.item_id, active_item.default_warehouse_code):
            add_flagged_sku(flagged_map, FLAG_999, str(active_item.item_id))
        if active_item.is_supplemental:
            label = (
                f"{active_item.item_id}+{active_item.supplemental_item_id}"
                if active_item.supplemental_item_id
                else str(active_item.item_id)
            )
            add_flagged_sku(flagged_map, FLAG_SUPPLEMENTAL, label)
        valid_lines.append(OrderLineCreate(item_id=iid, quantity=qty))

    customer_no = entry_customer_no or pending.get("customer_no")
    flags = ordered_exception_flags(flagged_map, is_rush=is_rush)
    hold_flags = {FLAG_OBSOLETE, FLAG_RX, FLAG_999, FLAG_SUPPLEMENTAL}
    needs_hold = bool(set(flags) & hold_flags) or not customer_no or bool(missing_skus)

    if not needs_hold and valid_lines:
        invoice_num = str(
            pending.get("invoice_number")
            or entry_invoice_number
            or entry_po_number
            or f"LOG-{log_id}"
        ).strip()
        existing_so = (
            await db.execute(
                select(SalesOrderHeader).where(SalesOrderHeader.invoice_number == invoice_num)
            )
        ).scalar_one_or_none()
        existing_so_num = existing_so.so_number if existing_so is not None else None

        # Close autobegun read transaction before entering explicit write transactions
        if db.in_transaction():
            await db.rollback()

        if existing_so_num is None:
            header = await create_order_transactional(
                db,
                OrderCreateRequest(
                    customer_no=int(customer_no),
                    bill_to_customer_no=pending.get("bill_to_customer_no") or int(customer_no),
                    ship_to_customer_no=pending.get("ship_to_customer_no") or int(customer_no),
                    invoice_number=invoice_num,
                    po_number=pending.get("po_number") or entry_po_number or invoice_num,
                    email_id=entry_email_id,
                    source_attachment=entry_source_attachment,
                    exception_flags=flags,
                    flagged_items_map=flagged_map,
                    items=valid_lines,
                    comments=format_exception_comments(flagged_map, is_rush=is_rush) or "Retried & auto-validated",
                ),
            )
            so_num = header.so_number
            header_flags = list(header.exception_flags or [])
            header_flagged_map = dict(header.flagged_items_map or {})
        else:
            so_num = existing_so_num
            hdr = await db.get(SalesOrderHeader, so_num)
            header_flags = list(hdr.exception_flags or [])
            header_flagged_map = dict(hdr.flagged_items_map or {})

        if db.in_transaction():
            await db.rollback()

        shipment = await create_shipment_transactional(db, so_num)
        shp_id = shipment.shipment_id
        if db.in_transaction():
            await db.rollback()
        async with db.begin():
            fresh = await db.get(BusinessOrderLog, log_id)
            if fresh is not None:
                fresh.so_number = so_num
                fresh.processing_status = "SUCCESS"
                fresh.exception_flags = header_flags
                fresh.flagged_items_map = header_flagged_map
                fresh.comments = f"Retried cleanly -> {so_num} / {shp_id}"
        return LogRetryResponse(
            log_id=log_id,
            status="processed",
            mode="direct_revalidation",
            detail=f"Retry succeeded and created {so_num} ({shp_id}).",
            so_number=so_num,
        )

    extra = f"Missing SKUs: {', '.join(missing_skus)}" if missing_skus else ""
    new_comments = format_exception_comments(flagged_map, is_rush=is_rush, extra_note=extra)
    if db.in_transaction():
        await db.rollback()
    async with db.begin():
        fresh = await db.get(BusinessOrderLog, log_id)
        if fresh is not None:
            fresh.processing_status = "MANUAL_REVIEW" if (valid_lines or missing_skus or not customer_no) else "FAILED_VALIDATION"
            fresh.exception_flags = flags
            fresh.flagged_items_map = flagged_map
            if new_comments:
                fresh.comments = f"Retry re-evaluated: {new_comments}"
    return LogRetryResponse(
        log_id=log_id,
        status="manual_review",
        mode="direct_revalidation",
        detail=f"Retry re-evaluated against live catalog ({new_comments or 'held for review'}).",
        so_number=entry_so_number,
    )


@router.post("/test/burst", response_model=BurstTestResponse)
async def trigger_burst_test() -> BurstTestResponse:
    """Trigger the simulated 5-invoice burst test via Redis Pub-Sub."""
    from agents.bus import RedisEventBus
    from agents.email_monitor import EmailMonitorAgent
    from scripts.generate_samples import SAMPLE_DIR, generate_all

    settings = get_settings()
    sample_dir = Path(SAMPLE_DIR)
    email_files = sorted(sample_dir.glob("email_*.json"))
    if len(email_files) < 5:
        email_files = generate_all(sample_dir)

    bus = RedisEventBus(settings.redis_url)
    try:
        await bus.ping()
    except Exception as exc:
        await bus.close()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                f"Redis is not reachable at {settings.redis_url} ({exc}). "
                "Start Redis & workers before running the live burst test."
            ),
        ) from exc

    try:
        monitor = EmailMonitorAgent(bus=bus, settings=settings)
        channels = await monitor.ingest_burst(email_files)
    finally:
        await bus.close()

    return BurstTestResponse(
        status="dispatched",
        published_count=len(channels),
        channels=channels,
    )
