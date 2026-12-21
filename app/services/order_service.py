"""Transactional order creation and shipment reservation with PostgreSQL row-level locking."""

from collections import defaultdict
from contextlib import asynccontextmanager
from decimal import Decimal
import asyncio
import weakref

from fastapi import HTTPException, status
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import (
    BusinessOrderLog,
    Customer,
    Item,
    SalesOrderHeader,
    SalesOrderLine,
    Shipment,
)
from app.schemas import OrderCreateRequest, OrderLineCreate
from app.services.exception_rules import (
    FLAG_999,
    FLAG_SUPERSEDED,
    FLAG_SUPPLEMENTAL,
    add_flagged_sku,
    is_999_sku,
)

# SQLite ignores SELECT ... FOR UPDATE and allows concurrent readers before write lock upgrade;
# serialize SQLite write transactions per event loop while keeping PostgreSQL fully concurrent.
_SQLITE_WRITE_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


@asynccontextmanager
async def _dialect_write_guard(session: AsyncSession):
    dialect_name = session.bind.dialect.name if session.bind is not None else "postgresql"
    if dialect_name == "sqlite":
        loop = asyncio.get_running_loop()
        lock = _SQLITE_WRITE_LOCKS.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _SQLITE_WRITE_LOCKS[loop] = lock
        async with lock:
            yield
    else:
        yield


async def _next_sequence_number(
    session: AsyncSession, seq_name: str, fallback_model, fallback_col
) -> int:
    """Fetch next sequence integer on PostgreSQL, or compute monotonically on SQLite."""
    dialect_name = session.bind.dialect.name if session.bind is not None else "postgresql"
    if dialect_name == "postgresql":
        result = await session.execute(text(f"SELECT nextval('{seq_name}')"))
        return int(result.scalar_one())

    # SQLite fallback: parse max existing suffix under _SQLITE_WRITE_LOCK
    res = await session.execute(select(fallback_col))
    existing_ids = res.scalars().all()
    max_num = 10000
    for val in existing_ids:
        try:
            num = int(str(val).split("-")[-1])
            if num > max_num:
                max_num = num
        except ValueError:
            continue
    return max_num + 1


def _format_shipping_address(customer: Customer) -> str:
    parts = [
        customer.street_address,
        customer.city,
        " ".join(p for p in [customer.state, customer.zip_code] if p),
        customer.country,
    ]
    cleaned = ", ".join(p.strip() for p in parts if p and p.strip())
    return cleaned or f"Customer {customer.customer_no} Primary Address"


async def create_order_transactional(
    session: AsyncSession, payload: OrderCreateRequest
) -> SalesOrderHeader:
    """Create a sales order atomically using SELECT ... FOR UPDATE on items."""
    async with _dialect_write_guard(session):
        async with session.begin():
            customer = await session.get(Customer, payload.customer_no)
            if customer is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Customer {payload.customer_no} not found",
                )

            dup_stmt = select(SalesOrderHeader).where(
                SalesOrderHeader.invoice_number == payload.invoice_number.strip()
            )
            existing_order = (await session.execute(dup_stmt)).scalar_one_or_none()
            if existing_order is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Invoice {payload.invoice_number} already processed as {existing_order.so_number}",
                )

            # Discover all referenced item IDs (requested + superseded replacements + supplemental add-ons)
            requested_ids = sorted({line.item_id for line in payload.items})
            discover_stmt = select(Item).where(Item.item_id.in_(requested_ids))
            discovered = {it.item_id: it for it in (await session.execute(discover_stmt)).scalars().all()}

            missing_initial = [iid for iid in requested_ids if iid not in discovered]
            if missing_initial:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Item(s) not found: {missing_initial}",
                )

            all_needed_ids = set(requested_ids)
            extra_ids: set[int] = set()
            for it in discovered.values():
                if it.is_superseded and it.superseded_items:
                    extra_ids.add(it.superseded_items)
                if it.is_supplemental and it.supplemental_item_id:
                    extra_ids.add(it.supplemental_item_id)

            if extra_ids - all_needed_ids:
                second_stmt = select(Item).where(Item.item_id.in_(sorted(extra_ids - all_needed_ids)))
                for it in (await session.execute(second_stmt)).scalars().all():
                    discovered[it.item_id] = it
                    if it.is_supplemental and it.supplemental_item_id:
                        extra_ids.add(it.supplemental_item_id)
                all_needed_ids.update(extra_ids)

            sorted_lock_ids = sorted(all_needed_ids)
            lock_stmt = (
                select(Item)
                .where(Item.item_id.in_(sorted_lock_ids))
                .order_by(Item.item_id.asc())
                .with_for_update()
            )
            locked_items = (await session.execute(lock_stmt)).scalars().all()
            items_by_id: dict[int, Item] = {item.item_id: item for item in locked_items}

            missing_ids = [iid for iid in sorted_lock_ids if iid not in items_by_id]
            if missing_ids:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Item(s) not found: {missing_ids}",
                )

            # Resolve superseded replacements and supplemental add-ons
            exception_flags = list(payload.exception_flags)
            flagged_items_map: dict[str, list[str]] = {
                k: list(v) for k, v in payload.flagged_items_map.items()
            }
            effective_lines: list[tuple[Item, int]] = []
            has_rx_items = False

            for req_line in payload.items:
                orig_item = items_by_id[req_line.item_id]
                active_item = orig_item

                if orig_item.is_superseded and orig_item.superseded_items:
                    active_item = items_by_id[orig_item.superseded_items]
                    add_flagged_sku(
                        flagged_items_map,
                        FLAG_SUPERSEDED,
                        f"{orig_item.item_id}->{active_item.item_id}",
                    )
                    if FLAG_SUPERSEDED not in exception_flags:
                        exception_flags.append(FLAG_SUPERSEDED)

                lifecycle = active_item.product_lifecycle_state_id.strip().upper()
                if active_item.is_obsolete or lifecycle in {"OBSOLETE", "DISCONTINUED"}:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=f"Item {active_item.item_id} ({active_item.item_description}) is {lifecycle}",
                    )

                if active_item.is_rx or "(RX)" in active_item.item_description.upper():
                    has_rx_items = True

                if is_999_sku(active_item.item_id, active_item.default_warehouse_code) or is_999_sku(
                    orig_item.item_id, orig_item.default_warehouse_code
                ):
                    add_flagged_sku(flagged_items_map, FLAG_999, str(active_item.item_id))
                    if FLAG_999 not in exception_flags:
                        exception_flags.append(FLAG_999)

                effective_lines.append((active_item, req_line.quantity))

                if active_item.is_supplemental and active_item.supplemental_item_id:
                    supp_item = items_by_id[active_item.supplemental_item_id]
                    supp_lifecycle = supp_item.product_lifecycle_state_id.strip().upper()
                    if supp_item.is_obsolete or supp_lifecycle in {"OBSOLETE", "DISCONTINUED"}:
                        raise HTTPException(
                            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail=f"Supplemental item {supp_item.item_id} ({supp_item.item_description}) is {supp_lifecycle}",
                        )
                    if supp_item.is_rx or "(RX)" in supp_item.item_description.upper():
                        has_rx_items = True
                    add_flagged_sku(
                        flagged_items_map,
                        FLAG_SUPPLEMENTAL,
                        f"{active_item.item_id}+{supp_item.item_id}",
                    )
                    if FLAG_SUPPLEMENTAL not in exception_flags:
                        exception_flags.append(FLAG_SUPPLEMENTAL)
                    if is_999_sku(supp_item.item_id, supp_item.default_warehouse_code):
                        add_flagged_sku(flagged_items_map, FLAG_999, str(supp_item.item_id))
                        if FLAG_999 not in exception_flags:
                            exception_flags.append(FLAG_999)
                    effective_lines.append((supp_item, req_line.quantity))

            # Aggregate demand per effective item_id and verify/deduct stock
            demand_by_item: dict[int, int] = defaultdict(int)
            for eff_item, qty in effective_lines:
                demand_by_item[eff_item.item_id] += qty

            sorted_item_ids = sorted(demand_by_item.keys())
            for item_id in sorted_item_ids:
                item = items_by_id[item_id]
                lifecycle = item.product_lifecycle_state_id.strip().upper()
                if lifecycle != "DIRECT DELIVERY":
                    required_qty = demand_by_item[item_id]
                    if item.stock_qty < required_qty:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=(
                                f"Insufficient stock for item {item.item_id}: "
                                f"requested {required_qty}, available {item.stock_qty}"
                            ),
                        )

            # Deduct stock for STOCKED items; skip deduction for DIRECT DELIVERY
            for item_id in sorted_item_ids:
                item = items_by_id[item_id]
                lifecycle = item.product_lifecycle_state_id.strip().upper()
                if lifecycle != "DIRECT DELIVERY":
                    item.stock_qty -= demand_by_item[item_id]

            seq_num = await _next_sequence_number(
                session, "so_number_seq", SalesOrderHeader, SalesOrderHeader.so_number
            )
            so_number = f"SO-{seq_num}"

            total_amount = Decimal("0.00")
            order_lines: list[SalesOrderLine] = []
            for idx, (item, qty) in enumerate(effective_lines, start=1):
                lifecycle = item.product_lifecycle_state_id.strip().upper()
                unit_price = Decimal(item.unit_price)
                line_total = (unit_price * Decimal(qty)).quantize(Decimal("0.01"))
                total_amount += line_total

                if lifecycle == "DIRECT DELIVERY":
                    fulfillment_type = "DIRECT_DELIVERY"
                else:
                    wh = item.default_warehouse_code or "100"
                    fulfillment_type = f"WAREHOUSE_{wh}"

                order_lines.append(
                    SalesOrderLine(
                        so_number=so_number,
                        line_number=idx,
                        item_id=item.item_id,
                        quantity=qty,
                        unit_price=unit_price,
                        line_total=line_total,
                        fulfillment_type=fulfillment_type,
                    )
                )

            comment_text = payload.comments
            if has_rx_items and "RX" not in (comment_text or "").upper():
                rx_note = "Order contains (RX) regulated items"
                comment_text = f"{comment_text}; {rx_note}" if comment_text else rx_note

            header = SalesOrderHeader(
                so_number=so_number,
                customer_no=payload.customer_no,
                bill_to_customer_no=payload.bill_to_customer_no or payload.customer_no,
                ship_to_customer_no=payload.ship_to_customer_no or payload.customer_no,
                invoice_number=payload.invoice_number.strip(),
                po_number=payload.po_number or payload.invoice_number.strip(),
                email_id=payload.email_id,
                source_attachment=payload.source_attachment,
                status="CONFIRMED",
                has_rx_items=has_rx_items or ("RX" in exception_flags),
                exception_flags=exception_flags,
                flagged_items_map=flagged_items_map,
                total_amount=total_amount.quantize(Decimal("0.01")),
                comments=comment_text,
                lines=order_lines,
            )
            session.add(header)

    # Refresh with relationships loaded
    stmt = (
        select(SalesOrderHeader)
        .options(
            selectinload(SalesOrderHeader.customer),
            selectinload(SalesOrderHeader.lines).selectinload(SalesOrderLine.item),
            selectinload(SalesOrderHeader.shipments),
        )
        .where(SalesOrderHeader.so_number == so_number)
    )
    return (await session.execute(stmt)).scalar_one()


async def create_shipment_transactional(
    session: AsyncSession, so_number: str, *, force_ship: bool = False
) -> Shipment:
    """Reserve items, create a shipment record, and update the sales order status."""
    async with _dialect_write_guard(session):
        async with session.begin():
            header_stmt = (
                select(SalesOrderHeader)
                .options(selectinload(SalesOrderHeader.lines).selectinload(SalesOrderLine.item))
                .where(SalesOrderHeader.so_number == so_number)
                .with_for_update()
            )
            header = (await session.execute(header_stmt)).scalar_one_or_none()
            if header is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Sales order {so_number} not found",
                )

            if header.status == "REJECTED":
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Sales order {so_number} is REJECTED and cannot be shipped",
                )

            for line in header.lines:
                if line.item is not None:
                    lifecycle = line.item.product_lifecycle_state_id.strip().upper()
                    if line.item.is_obsolete or lifecycle in {"OBSOLETE", "DISCONTINUED"}:
                        raise HTTPException(
                            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail=(
                                f"Cannot ship obsolete/discontinued item {line.item_id} "
                                f"on sales order {so_number}"
                            ),
                        )

            existing_shp_stmt = select(Shipment).where(Shipment.so_number == so_number)
            existing_shp = (await session.execute(existing_shp_stmt)).scalar_one_or_none()
            if existing_shp is not None:
                if force_ship and existing_shp.shipment_status != "SHIPPED":
                    existing_shp.shipment_status = "SHIPPED"
                    header.status = "SHIPPED"
                return existing_shp

            customer = await session.get(Customer, header.customer_no)
            shipping_address = (
                _format_shipping_address(customer)
                if customer is not None
                else f"Customer {header.customer_no}"
            )

            # Determine warehouse code from lines
            warehouse_codes = [
                line.fulfillment_type.replace("WAREHOUSE_", "")
                for line in header.lines
                if line.fulfillment_type.startswith("WAREHOUSE_")
            ]
            warehouse_code = warehouse_codes[0] if warehouse_codes else "DIRECT"

            if header.has_rx_items and not force_ship:
                shipment_status = "RESERVED"
                header.status = "ON_HOLD_RX"
            else:
                shipment_status = "SHIPPED"
                header.status = "SHIPPED"

            seq_num = await _next_sequence_number(
                session, "shipment_id_seq", Shipment, Shipment.shipment_id
            )
            shipment_id = f"SHP-{seq_num}"

            shipment = Shipment(
                shipment_id=shipment_id,
                so_number=header.so_number,
                warehouse_code=warehouse_code,
                shipping_address=shipping_address,
                shipment_status=shipment_status,
            )
            session.add(shipment)

    return await session.get(Shipment, shipment_id)


async def approve_rx_shipment_transactional(session: AsyncSession, so_number: str) -> Shipment:
    """Approve an ON_HOLD_RX order, release its shipment to SHIPPED, and update audit logs."""
    async with _dialect_write_guard(session):
        async with session.begin():
            header_stmt = (
                select(SalesOrderHeader)
                .options(selectinload(SalesOrderHeader.lines).selectinload(SalesOrderLine.item))
                .where(SalesOrderHeader.so_number == so_number)
                .with_for_update()
            )
            header = (await session.execute(header_stmt)).scalar_one_or_none()
            if header is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Sales order {so_number} not found",
                )

            if header.status == "REJECTED":
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Sales order {so_number} is REJECTED and cannot be approved",
                )

            obsolete_ids = [
                line.item_id
                for line in header.lines
                if line.item is not None
                and (
                    line.item.is_obsolete
                    or line.item.product_lifecycle_state_id.strip().upper()
                    in {"OBSOLETE", "DISCONTINUED"}
                )
            ]
            if obsolete_ids:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Obsolete item(s) cannot enter shipments: {obsolete_ids}",
                )

            header.status = "SHIPPED"
            approval_note = "RX approved and shipment released"
            header.comments = (
                f"{header.comments}; {approval_note}" if header.comments else approval_note
            )

            shp_stmt = (
                select(Shipment)
                .where(Shipment.so_number == so_number)
                .with_for_update()
            )
            shipment = (await session.execute(shp_stmt)).scalar_one_or_none()
            if shipment is not None:
                shipment.shipment_status = "SHIPPED"
                shipment_id = shipment.shipment_id
            else:
                customer = await session.get(Customer, header.customer_no)
                shipping_address = (
                    _format_shipping_address(customer)
                    if customer is not None
                    else f"Customer {header.customer_no}"
                )
                warehouse_codes = [
                    line.fulfillment_type.replace("WAREHOUSE_", "")
                    for line in header.lines
                    if line.fulfillment_type.startswith("WAREHOUSE_")
                ]
                warehouse_code = warehouse_codes[0] if warehouse_codes else "DIRECT"
                seq_num = await _next_sequence_number(
                    session, "shipment_id_seq", Shipment, Shipment.shipment_id
                )
                shipment_id = f"SHP-{seq_num}"
                session.add(
                    Shipment(
                        shipment_id=shipment_id,
                        so_number=header.so_number,
                        warehouse_code=warehouse_code,
                        shipping_address=shipping_address,
                        shipment_status="SHIPPED",
                    )
                )

            # Sync matching business audit log entries
            logs_stmt = select(BusinessOrderLog).where(
                BusinessOrderLog.so_number == so_number
            )
            logs = (await session.execute(logs_stmt)).scalars().all()
            for log in logs:
                log.processing_status = "SUCCESS"
                if approval_note not in (log.comments or ""):
                    log.comments = (
                        f"{log.comments}; {approval_note}"
                        if log.comments
                        else approval_note
                    )

    return await session.get(Shipment, shipment_id)


async def approve_manual_review_log_transactional(
    session: AsyncSession,
    log_id: int,
    override_customer_no: int | None = None,
) -> BusinessOrderLog:
    """Approve a MANUAL_REVIEW log, creating SO + Shipment for valid non-obsolete items."""
    entry = await session.get(BusinessOrderLog, log_id)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Business log {log_id} not found",
        )

    # Path A: Sales Order already exists (e.g. ON_HOLD_RX) -> release shipment (never obsolete)
    if entry.so_number:
        so_num = entry.so_number
        if session.in_transaction():
            await session.rollback()
        await approve_rx_shipment_transactional(session, so_num)
        return await session.get(BusinessOrderLog, log_id)

    # Path B: Held in Extraction / Validation with pending_order_payload -> filter obsolete, create SO + Shipment
    pending = dict(entry.pending_order_payload) if entry.pending_order_payload else None
    entry_customer_no = entry.customer_no
    entry_invoice_number = entry.invoice_number
    entry_po_number = entry.po_number
    entry_email_id = entry.email_id
    entry_source_attachment = entry.source_attachment
    entry_exception_flags = list(entry.exception_flags or [])
    entry_flagged_items_map = dict(entry.flagged_items_map or {})
    entry_comments = entry.comments

    if pending and pending.get("items"):
        raw_customer_no = (
            override_customer_no
            or entry_customer_no
            or pending.get("customer_no")
        )
        if not raw_customer_no:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Customer number is required to approve and create shipment.",
            )
        customer_no = int(raw_customer_no)

        raw_items = list(pending.get("items") or [])
        item_ids = sorted(
            {int(line["item_id"]) for line in raw_items if line.get("item_id") is not None}
        )
        db_items: dict[int, Item] = {}
        if item_ids:
            res = await session.execute(select(Item).where(Item.item_id.in_(item_ids)))
            db_items = {it.item_id: it for it in res.scalars().all()}

        # Check superseded targets as well so superseded obsolete SKUs can still ship as replacements
        supp_target_ids = sorted(
            {
                it.superseded_items
                for it in db_items.values()
                if it.is_superseded and it.superseded_items
            }
        )
        if supp_target_ids:
            res2 = await session.execute(select(Item).where(Item.item_id.in_(supp_target_ids)))
            for it in res2.scalars().all():
                db_items[it.item_id] = it

        kept_lines: list[OrderLineCreate] = []
        excluded_obsolete: list[int] = []
        for raw_line in raw_items:
            raw_iid = raw_line.get("item_id")
            if raw_iid is None:
                continue
            iid = int(raw_iid)
            qty = int(raw_line.get("quantity") or 1)
            item_obj = db_items.get(iid)
            if item_obj is None:
                excluded_obsolete.append(iid)
                continue

            if item_obj.is_superseded and item_obj.superseded_items:
                rep_obj = db_items.get(item_obj.superseded_items)
                rep_lifecycle = (
                    rep_obj.product_lifecycle_state_id.strip().upper() if rep_obj else ""
                )
                if (
                    rep_obj is None
                    or rep_obj.is_obsolete
                    or rep_lifecycle in {"OBSOLETE", "DISCONTINUED"}
                ):
                    excluded_obsolete.append(iid)
                    continue
                kept_lines.append(OrderLineCreate(item_id=iid, quantity=qty))
                continue

            lifecycle = item_obj.product_lifecycle_state_id.strip().upper()
            if item_obj.is_obsolete or lifecycle in {"OBSOLETE", "DISCONTINUED"}:
                excluded_obsolete.append(iid)
                continue
            kept_lines.append(OrderLineCreate(item_id=iid, quantity=qty))

        if not kept_lines:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    f"Cannot move log {log_id} to shipments: all items are OBSOLETE/invalid "
                    f"({excluded_obsolete})."
                ),
            )

        invoice_num = str(
            pending.get("invoice_number") or entry_invoice_number or entry_po_number or f"LOG-{log_id}"
        ).strip()

        existing_so = (
            await session.execute(
                select(SalesOrderHeader).where(SalesOrderHeader.invoice_number == invoice_num)
            )
        ).scalar_one_or_none()
        existing_so_num = existing_so.so_number if existing_so is not None else None

        # Close autobegun read transaction before entering explicit write transactions
        if session.in_transaction():
            await session.rollback()

        if existing_so_num is None:
            order_req = OrderCreateRequest(
                customer_no=customer_no,
                bill_to_customer_no=pending.get("bill_to_customer_no") or customer_no,
                ship_to_customer_no=pending.get("ship_to_customer_no") or customer_no,
                invoice_number=invoice_num,
                po_number=pending.get("po_number") or entry_po_number or invoice_num,
                email_id=pending.get("email_id") or entry_email_id,
                source_attachment=pending.get("source_attachment") or entry_source_attachment,
                exception_flags=list(pending.get("exception_flags") or entry_exception_flags),
                flagged_items_map=dict(
                    pending.get("flagged_items_map") or entry_flagged_items_map
                ),
                items=kept_lines,
                comments=pending.get("comments") or entry_comments,
            )
            header = await create_order_transactional(session, order_req)
        else:
            header = await session.get(SalesOrderHeader, existing_so_num)

        header_so = header.so_number
        header_bill_to = header.bill_to_customer_no or customer_no
        header_ship_to = header.ship_to_customer_no or customer_no
        header_flags = list(header.exception_flags or [])
        header_flagged_map = dict(header.flagged_items_map or {})
        if session.in_transaction():
            await session.rollback()

        shipment = await create_shipment_transactional(
            session, header_so, force_ship=True
        )
        shipment_id_str = shipment.shipment_id
        if session.in_transaction():
            await session.rollback()

        async with _dialect_write_guard(session):
            async with session.begin():
                fresh_entry = await session.get(BusinessOrderLog, log_id)
                if fresh_entry is not None:
                    fresh_entry.so_number = header_so
                    fresh_entry.customer_no = customer_no
                    fresh_entry.bill_to_customer_no = str(header_bill_to)
                    fresh_entry.ship_to_customer_no = str(header_ship_to)
                    fresh_entry.processing_status = "SUCCESS"
                    fresh_entry.exception_flags = header_flags
                    fresh_entry.flagged_items_map = header_flagged_map
                    note_parts = [
                        f"Reviewed & moved to shipment {shipment_id_str} ({header_so})"
                    ]
                    if excluded_obsolete:
                        note_parts.append(
                            f"Excluded OBSOLETE item(s): {', '.join(str(x) for x in excluded_obsolete)}"
                        )
                    approval_note = "; ".join(note_parts)
                    if approval_note not in (fresh_entry.comments or ""):
                        fresh_entry.comments = (
                            f"{fresh_entry.comments}; {approval_note}"
                            if fresh_entry.comments
                            else approval_note
                        )
                    entry = fresh_entry

        await session.refresh(entry)
        return entry

    # Path C: Non-order manual review (e.g. CUSTOMER_CARE inquiry with no PO)
    if session.in_transaction():
        await session.rollback()
    async with _dialect_write_guard(session):
        async with session.begin():
            fresh_entry = await session.get(BusinessOrderLog, log_id)
            if fresh_entry is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Business log {log_id} not found",
                )
            fresh_entry.processing_status = "SUCCESS"
            note = "Reviewed & resolved by operator"
            if note not in (fresh_entry.comments or ""):
                fresh_entry.comments = (
                    f"{fresh_entry.comments}; {note}" if fresh_entry.comments else note
                )
            entry = fresh_entry
    await session.refresh(entry)
    return entry
