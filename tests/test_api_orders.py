"""Tests for Excel seeding, FastAPI warehouse/order endpoints, and stock concurrency."""

import asyncio
from decimal import Decimal

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_seeded_master_data_and_lookups(api_client: AsyncClient) -> None:
    cust = await api_client.get("/api/customers/200115")
    assert cust.status_code == 200
    assert cust.json()["customer_name"] == "APEX WELLNESS & REHAB CENTER"

    missing_cust = await api_client.get("/api/customers/999999")
    assert missing_cust.status_code == 404

    stocked = await api_client.get("/api/items/501001")
    assert stocked.status_code == 200
    assert stocked.json()["product_lifecycle_state_id"] == "STOCKED"
    assert stocked.json()["stock_qty"] == 100

    obsolete = await api_client.get("/api/items/501019")
    assert obsolete.status_code == 200
    assert obsolete.json()["product_lifecycle_state_id"] == "OBSOLETE"
    assert obsolete.json()["stock_qty"] == 0

    direct = await api_client.get("/api/items/501006")
    assert direct.status_code == 200
    assert direct.json()["product_lifecycle_state_id"] == "DIRECT DELIVERY"
    assert direct.json()["default_warehouse_code"] is None


@pytest.mark.asyncio
async def test_order_and_shipment_lifecycle(api_client: AsyncClient) -> None:
    # 1. Valid stocked order
    resp = await api_client.post(
        "/api/orders",
        json={
            "customer_no": 200115,
            "invoice_number": "INV-TEST-001",
            "items": [{"item_id": 501001, "quantity": 12}, {"item_id": 501002, "quantity": 3}],
        },
    )
    assert resp.status_code == 201, resp.text
    order = resp.json()
    assert order["so_number"].startswith("SO-")
    assert order["has_rx_items"] is False
    assert Decimal(order["total_amount"]) == Decimal("750.00")
    assert {l["fulfillment_type"] for l in order["lines"]} == {"WAREHOUSE_100"}

    # Stock deducted
    item1 = (await api_client.get("/api/items/501001")).json()
    assert item1["stock_qty"] == 88

    # Ship order
    shp_resp = await api_client.post(f"/api/shipments/{order['so_number']}")
    assert shp_resp.status_code == 201
    shp = shp_resp.json()
    assert shp["shipment_status"] == "SHIPPED"
    assert shp["warehouse_code"] == "100"

    updated_order = (await api_client.get(f"/api/orders/{order['so_number']}")).json()
    assert updated_order["status"] == "SHIPPED"


@pytest.mark.asyncio
async def test_rx_and_direct_delivery_order(api_client: AsyncClient) -> None:
    resp = await api_client.post(
        "/api/orders",
        json={
            "customer_no": 200145,
            "invoice_number": "INV-TEST-RX",
            "items": [
                {"item_id": 501015, "quantity": 4},  # (RX) STOCKED
                {"item_id": 501006, "quantity": 2},  # DIRECT DELIVERY
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    order = resp.json()
    assert order["has_rx_items"] is True
    by_item = {l["item_id"]: l for l in order["lines"]}
    assert by_item[501015]["fulfillment_type"] == "WAREHOUSE_100"
    assert by_item[501006]["fulfillment_type"] == "DIRECT_DELIVERY"

    # Stock deducted only for STOCKED item, skipped for DIRECT DELIVERY
    assert (await api_client.get("/api/items/501015")).json()["stock_qty"] == 96
    assert (await api_client.get("/api/items/501006")).json()["stock_qty"] == 100

    shp = (await api_client.post(f"/api/shipments/{order['so_number']}")).json()
    assert shp["shipment_status"] == "RESERVED"

    updated_order = (await api_client.get(f"/api/orders/{order['so_number']}")).json()
    assert updated_order["status"] == "ON_HOLD_RX"


@pytest.mark.asyncio
async def test_rejects_obsolete_discontinued_and_oversell(api_client: AsyncClient) -> None:
    obs = await api_client.post(
        "/api/orders",
        json={
            "customer_no": 200160,
            "invoice_number": "INV-OBS",
            "items": [{"item_id": 501019, "quantity": 1}],
        },
    )
    assert obs.status_code == 422
    assert "OBSOLETE" in obs.json()["detail"]

    disc = await api_client.post(
        "/api/orders",
        json={
            "customer_no": 200160,
            "invoice_number": "INV-DISC",
            "items": [{"item_id": 501028, "quantity": 1}],
        },
    )
    assert disc.status_code == 422
    assert "DISCONTINUED" in disc.json()["detail"]

    # Concurrent burst oversell protection: 5 orders x 30 units of 501001 (stock=100)
    # Only 3 should succeed (90 units deducted, 10 remaining), 2 must get 409 Conflict.
    async def _place(idx: int):
        return await api_client.post(
            "/api/orders",
            json={
                "customer_no": 200115,
                "invoice_number": f"INV-BURST-{idx}",
                "items": [{"item_id": 501001, "quantity": 30}],
            },
        )

    responses = await asyncio.gather(*[_place(i) for i in range(5)])
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [201, 201, 201, 409, 409]
    final_stock = (await api_client.get("/api/items/501001")).json()["stock_qty"]
    assert final_stock == 10


@pytest.mark.asyncio
async def test_dashboard_ui_and_rx_approval_flow(api_client: AsyncClient) -> None:
    # Static UI served at /dashboard/
    dash_html = await api_client.get("/dashboard/")
    assert dash_html.status_code == 200
    assert "Inbox2Order Control Center" in dash_html.text
    assert "Business Order Audit Tracker" in dash_html.text
    assert "Shipments &amp; Orders" in dash_html.text

    dash_js = await api_client.get("/dashboard/app.js")
    assert dash_js.status_code == 200
    assert "/api/logs" in dash_js.text

    # Create RX order + shipment -> ON_HOLD_RX / RESERVED
    order_resp = await api_client.post(
        "/api/orders",
        json={
            "customer_no": 200145,
            "invoice_number": "INV-DASH-RX-1",
            "items": [{"item_id": 501015, "quantity": 2}],
        },
    )
    assert order_resp.status_code == 201
    so_number = order_resp.json()["so_number"]
    await api_client.post(f"/api/shipments/{so_number}")

    await api_client.post(
        "/api/logs",
        json={
            "email_id": "email-dash-rx",
            "invoice_number": "INV-DASH-RX-1",
            "so_number": so_number,
            "customer_no": 200145,
            "contains_rx": True,
            "processing_status": "SUCCESS",
            "comments": "Order created with RX flag",
        },
    )

    # Verify /api/logs includes live order_status and /api/orders/{so_number} includes details
    logs = (await api_client.get("/api/logs")).json()
    assert logs[0]["order_status"] == "ON_HOLD_RX"

    detail = (await api_client.get(f"/api/orders/{so_number}")).json()
    assert detail["customer"]["customer_name"] == "HARBORVIEW SCHOOL DISTRICT"
    assert "BLOOD GLUCOSE" in detail["lines"][0]["item_description"]
    assert detail["shipments"][0]["shipment_status"] == "RESERVED"

    # Approve RX shipment -> SHIPPED
    approve_resp = await api_client.post(f"/api/shipments/{so_number}/approve")
    assert approve_resp.status_code == 200
    assert approve_resp.json()["shipment_status"] == "SHIPPED"

    logs_after = (await api_client.get("/api/logs")).json()
    assert logs_after[0]["order_status"] == "SHIPPED"
    assert "RX approved" in logs_after[0]["comments"]

    # Manual review log resolution without SO number
    mr_log = (
        await api_client.post(
            "/api/logs",
            json={
                "email_id": "email-mr-1",
                "processing_status": "MANUAL_REVIEW",
                "comments": "LLM timeout",
            },
        )
    ).json()
    resolved = await api_client.post(f"/api/logs/{mr_log['log_id']}/resolve")
    assert resolved.status_code == 200
    assert resolved.json()["processing_status"] == "SUCCESS"
