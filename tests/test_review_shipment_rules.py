"""Tests for review-to-shipment approval, obsolete guards, superseded/supplemental SKUs, 999 warehouse detection, retry, delete preservation, and shipment orders."""

from pathlib import Path
import asyncio

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from agents.bus import InMemoryEventBus
from agents.extraction_agent import ExtractionValidationAgent
from agents.supervisor_agent import SupervisorLoggerAgent
from app.config import Settings
from app.models import BusinessOrderLog, Item
from app.schemas import EmailOrderBatch, InvoiceLine, PurchaseOrder


@pytest.mark.asyncio
async def test_superseded_supplemental_and_warehouse_999_rules(
    api_client: AsyncClient, db_session_factory
) -> None:
    """Verify superseded replacement, supplemental addition, and warehouse 999 detection."""
    async with db_session_factory() as session:
        async with session.begin():
            # 501019 is OBSOLETE in Excel; mark it SUPERSEDED -> 501002
            await session.execute(
                update(Item)
                .where(Item.item_id == 501019)
                .values(is_superseded=True, superseded_items=501002)
            )
            # Mark 501003 as SUPPLEMENTAL adding 501004
            await session.execute(
                update(Item)
                .where(Item.item_id == 501003)
                .values(is_supplemental=True, supplemental_item_id=501004)
            )
            # Mark 501005 with default_warehouse_code = '999'
            await session.execute(
                update(Item)
                .where(Item.item_id == 501005)
                .values(default_warehouse_code="999")
            )

    orig_501002 = (await api_client.get("/api/items/501002")).json()["stock_qty"]
    orig_501003 = (await api_client.get("/api/items/501003")).json()["stock_qty"]
    orig_501004 = (await api_client.get("/api/items/501004")).json()["stock_qty"]
    orig_501005 = (await api_client.get("/api/items/501005")).json()["stock_qty"]

    resp = await api_client.post(
        "/api/orders",
        json={
            "customer_no": 200145,
            "invoice_number": "INV-SUP-999-01",
            "po_number": "PO-SUP-999-01",
            "items": [
                {"item_id": 501019, "quantity": 2},  # superseded -> 501002
                {"item_id": 501003, "quantity": 3},  # supplemental -> adds 501004 (qty 3)
                {"item_id": 501005, "quantity": 1},  # warehouse 999
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    order = resp.json()

    line_item_ids = [line["item_id"] for line in order["lines"]]
    assert 501019 not in line_item_ids
    assert line_item_ids == [501002, 501003, 501004, 501005]
    assert order["lines"][0]["quantity"] == 2
    assert order["lines"][1]["quantity"] == 3
    assert order["lines"][2]["quantity"] == 3  # supplemental item 501004 added!
    assert "SUPERSEDED" in order["exception_flags"]
    assert "SUPPLEMENTAL" in order["exception_flags"]
    assert "999" in order["exception_flags"]

    # Stock verified on effective lines only
    assert (await api_client.get("/api/items/501002")).json()["stock_qty"] == orig_501002 - 2
    assert (await api_client.get("/api/items/501003")).json()["stock_qty"] == orig_501003 - 3
    assert (await api_client.get("/api/items/501004")).json()["stock_qty"] == orig_501004 - 3
    assert (await api_client.get("/api/items/501005")).json()["stock_qty"] == orig_501005 - 1

    shp_resp = await api_client.post(f"/api/shipments/{order['so_number']}")
    assert shp_resp.status_code == 201

    joined = await api_client.get("/api/shipments/orders")
    assert joined.status_code == 200
    rows = joined.json()
    assert len(rows) == 1
    assert rows[0]["so_number"] == order["so_number"]
    assert rows[0]["po_number"] == "PO-SUP-999-01"
    assert rows[0]["customer_no"] == 200145
    assert "HARBORVIEW" in rows[0]["customer_name"].upper()
    assert rows[0]["shipment_status"] == "SHIPPED"


@pytest.mark.asyncio
async def test_manual_review_approval_ships_valid_excludes_obsolete_and_blocks_all_obsolete(
    api_client: AsyncClient, db_session_factory
) -> None:
    """Approving MANUAL_REVIEW creates SO+Shipment excluding OBSOLETE items; all-OBSOLETE fails 422."""
    # Case 1: Mixed valid (501002) + OBSOLETE (501019) held for fuzzy customer match
    log_mixed_resp = await api_client.post(
        "/api/logs",
        json={
            "email_id": "email_mixed_review",
            "invoice_number": "PO-MIXED-100",
            "po_number": "PO-MIXED-100",
            "exception_flags": ["OBSOLETE"],
            "flagged_items_map": {"OBSOLETE": ["501019"]},
            "processing_status": "MANUAL_REVIEW",
            "comments": "Obsolete items: 501019 | Ship-To fuzzy match (0.65)",
            "pending_order_payload": {
                "customer_no": None,
                "invoice_number": "PO-MIXED-100",
                "po_number": "PO-MIXED-100",
                "items": [
                    {"item_id": 501002, "quantity": 4},
                    {"item_id": 501019, "quantity": 2},
                ],
                "exception_flags": ["OBSOLETE"],
                "flagged_items_map": {"OBSOLETE": ["501019"]},
            },
        },
    )
    assert log_mixed_resp.status_code == 201
    mixed_id = log_mixed_resp.json()["log_id"]

    # Missing customer_no rejected cleanly
    no_cust_resp = await api_client.post(f"/api/logs/{mixed_id}/resolve")
    assert no_cust_resp.status_code == 422

    # Approving with customer_no creates SO + Shipment ONLY with 501002
    approve_resp = await api_client.post(
        f"/api/logs/{mixed_id}/resolve",
        json={"customer_no": 200145},
    )
    assert approve_resp.status_code == 200, approve_resp.text
    resolved = approve_resp.json()
    assert resolved["processing_status"] == "SUCCESS"
    assert resolved["so_number"] is not None
    assert "Excluded OBSOLETE item(s): 501019" in (resolved["comments"] or "")

    so_data = (await api_client.get(f"/api/orders/{resolved['so_number']}")).json()
    assert [l["item_id"] for l in so_data["lines"]] == [501002]
    assert so_data["status"] == "SHIPPED"

    shp_rows = (await api_client.get("/api/shipments/orders")).json()
    assert len(shp_rows) == 1
    assert shp_rows[0]["so_number"] == resolved["so_number"]

    # Case 2: All-obsolete order cannot enter shipments even on approve
    log_all_obs_resp = await api_client.post(
        "/api/logs",
        json={
            "email_id": "email_all_obs",
            "invoice_number": "PO-ALL-OBS",
            "po_number": "PO-ALL-OBS",
            "customer_no": 200145,
            "exception_flags": ["OBSOLETE"],
            "flagged_items_map": {"OBSOLETE": ["501019"]},
            "processing_status": "MANUAL_REVIEW",
            "comments": "Obsolete items: 501019",
            "pending_order_payload": {
                "customer_no": 200145,
                "invoice_number": "PO-ALL-OBS",
                "po_number": "PO-ALL-OBS",
                "items": [{"item_id": 501019, "quantity": 1}],
                "exception_flags": ["OBSOLETE"],
                "flagged_items_map": {"OBSOLETE": ["501019"]},
            },
        },
    )
    obs_id = log_all_obs_resp.json()["log_id"]
    bad_approve = await api_client.post(f"/api/logs/{obs_id}/resolve")
    assert bad_approve.status_code == 422
    assert len((await api_client.get("/api/shipments/orders")).json()) == 1


@pytest.mark.asyncio
async def test_extraction_pipeline_persists_retry_payload_and_wh999(
    api_client: AsyncClient, db_session_factory
) -> None:
    """Extraction agent detects warehouse 999 and persists pending_order_payload for review -> shipment."""
    async with db_session_factory() as session:
        async with session.begin():
            await session.execute(
                update(Item)
                .where(Item.item_id == 501005)
                .values(default_warehouse_code="999")
            )

    bus = InMemoryEventBus()
    settings = Settings(llm_pacing_seconds=0.0, supervisor_max_retries=0)

    async def fake_extractor(_: str) -> EmailOrderBatch:
        return EmailOrderBatch(
            orders=[
                PurchaseOrder(
                    po_number="PO-WH999-OBS",
                    source_attachment="po_999.pdf",
                    customer_no=200145,
                    items=[
                        InvoiceLine(item_id="501005", description="WH 999 item", quantity=2),
                        InvoiceLine(item_id="501019", description="Obsolete item", quantity=1),
                    ],
                )
            ]
        )

    extraction = ExtractionValidationAgent(
        bus=bus, settings=settings, http_client=api_client, extractor=fake_extractor
    )
    supervisor = SupervisorLoggerAgent(
        bus=bus, settings=settings, http_client=api_client
    )

    from agents.events import CHANNEL_INVOICE_RECEIVED, InvoiceReceivedEvent

    evt = InvoiceReceivedEvent(
        email_id="email_wh999_pipeline",
        attachment_name="po_999.pdf",
        attachment_names=["po_999.pdf"],
        raw_text="PO-WH999-OBS for customer 200145",
    )
    stop_event = asyncio.Event()
    sup_task = asyncio.create_task(supervisor.run(stop_event))
    try:
        await asyncio.sleep(0.05)
        await bus.publish(CHANNEL_INVOICE_RECEIVED, evt)
        await extraction.process_event(evt)
        logs = []
        for _ in range(60):
            logs = (await api_client.get("/api/logs")).json()
            if len(logs) >= 1:
                break
            await asyncio.sleep(0.05)
    finally:
        stop_event.set()
        sup_task.cancel()
        await asyncio.gather(sup_task, return_exceptions=True)
        await bus.close()

    assert len(logs) == 1
    log = logs[0]
    assert log["processing_status"] == "MANUAL_REVIEW"
    assert "999" in log["exception_flags"]
    assert "OBSOLETE" in log["exception_flags"]
    assert log["has_retry_payload"] is True

    # Approve from dashboard -> creates shipment with 501005 and excludes obsolete 501019
    res = await api_client.post(f"/api/logs/{log['log_id']}/resolve")
    assert res.status_code == 200, res.text
    approved = res.json()
    assert approved["processing_status"] == "SUCCESS"
    order_detail = (await api_client.get(f"/api/orders/{approved['so_number']}")).json()
    assert [l["item_id"] for l in order_detail["lines"]] == [501005]
    assert order_detail["status"] == "SHIPPED"


@pytest.mark.asyncio
async def test_delete_log_keeps_shipment_and_retry_re_evaluates(
    api_client: AsyncClient, db_session_factory
) -> None:
    """Deleting a dashboard log keeps shipments/SO intact; Retry re-evaluates against updated DB."""
    order_resp = await api_client.post(
        "/api/orders",
        json={
            "customer_no": 200145,
            "invoice_number": "INV-DEL-TEST",
            "po_number": "PO-DEL-TEST",
            "items": [{"item_id": 501002, "quantity": 1}],
        },
    )
    so_num = order_resp.json()["so_number"]
    shp_resp = await api_client.post(f"/api/shipments/{so_num}")
    shp_id = shp_resp.json()["shipment_id"]

    log_resp = await api_client.post(
        "/api/logs",
        json={
            "email_id": "email_delete_test",
            "invoice_number": "INV-DEL-TEST",
            "po_number": "PO-DEL-TEST",
            "so_number": so_num,
            "customer_no": 200145,
            "processing_status": "SUCCESS",
            "comments": f"Shipped {shp_id}",
        },
    )
    log_id = log_resp.json()["log_id"]

    # Delete log entry
    del_resp = await api_client.delete(f"/api/logs/{log_id}")
    assert del_resp.status_code == 200
    assert del_resp.json()["status"] == "deleted"
    assert all(l["log_id"] != log_id for l in (await api_client.get("/api/logs")).json())

    # Verify SO and Shipment remain completely untouched!
    assert (await api_client.get(f"/api/orders/{so_num}")).status_code == 200
    shipments = (await api_client.get("/api/shipments/orders")).json()
    assert any(s["shipment_id"] == shp_id and s["so_number"] == so_num for s in shipments)

    # Create a held log referencing missing/obsolete 501019, then fix catalog (superseded -> 501002) and Retry
    held_resp = await api_client.post(
        "/api/logs",
        json={
            "email_id": "email_retry_test",
            "invoice_number": "PO-RETRY-01",
            "po_number": "PO-RETRY-01",
            "customer_no": 200145,
            "exception_flags": ["OBSOLETE"],
            "flagged_items_map": {"OBSOLETE": ["501019"]},
            "processing_status": "MANUAL_REVIEW",
            "comments": "Obsolete items: 501019",
            "pending_order_payload": {
                "customer_no": 200145,
                "invoice_number": "PO-RETRY-01",
                "po_number": "PO-RETRY-01",
                "items": [{"item_id": 501019, "quantity": 2}],
            },
        },
    )
    held_id = held_resp.json()["log_id"]

    # Admin updates item 501019 in catalog to superseded -> 501002
    async with db_session_factory() as session:
        async with session.begin():
            await session.execute(
                update(Item)
                .where(Item.item_id == 501019)
                .values(is_superseded=True, superseded_items=501002)
            )

    retry_resp = await api_client.post(f"/api/logs/{held_id}/retry")
    assert retry_resp.status_code == 200, retry_resp.text
    retry_body = retry_resp.json()
    assert retry_body["status"] == "processed"
    assert retry_body["so_number"] is not None

    updated_log = next(
        l for l in (await api_client.get("/api/logs")).json() if l["log_id"] == held_id
    )
    assert updated_log["processing_status"] == "SUCCESS"
    assert "SUPERSEDED" in updated_log["exception_flags"]
    so_detail = (await api_client.get(f"/api/orders/{retry_body['so_number']}")).json()
    assert [l["item_id"] for l in so_detail["lines"]] == [501002]
