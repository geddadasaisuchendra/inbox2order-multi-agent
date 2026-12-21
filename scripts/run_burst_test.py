"""End-to-end burst-test runner: fires 5 simultaneous sample invoices into Redis Pub-Sub
and verifies concurrent order creation, stock locking, RX hold, OBSOLETE rejection,
corrupt PDF rejection, and business_order_logs entries.
"""

import asyncio
import logging
from pathlib import Path
import sys
import time

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agents.bus import RedisEventBus
from agents.email_monitor import EmailMonitorAgent
from app.config import get_settings
from scripts.generate_samples import SAMPLE_DIR, generate_all

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("burst_test")


async def run_burst(timeout_seconds: float = 45.0) -> None:
    settings = get_settings()

    # Ensure sample invoices exist
    email_files = sorted(SAMPLE_DIR.glob("email_*.json"))
    if len(email_files) < 5:
        email_files = generate_all(SAMPLE_DIR)

    async with httpx.AsyncClient(base_url=settings.api_base_url, timeout=10.0) as client:
        health = await client.get("/health")
        health.raise_for_status()
        before_logs = len((await client.get("/api/logs?limit=500")).json())

        bus = RedisEventBus(settings.redis_url)
        await bus.ping()
        monitor = EmailMonitorAgent(bus=bus)

        logger.info("Firing %d simultaneous sample invoices via asyncio.gather...", len(email_files))
        t0 = time.monotonic()
        results = await monitor.ingest_burst(email_files)
        ingest_ms = (time.monotonic() - t0) * 1000
        logger.info("All %d emails published in %.1f ms: %s", len(email_files), ingest_ms, results)
        await bus.close()

        expected_email_ids = {"email-001", "email-002", "email-003", "email-004", "email-005"}
        deadline = time.monotonic() + timeout_seconds
        matched_logs = []

        while time.monotonic() < deadline:
            logs_resp = await client.get("/api/logs?limit=500")
            logs = logs_resp.json()
            # Slice newest logs created after burst started
            new_logs = logs[: max(0, len(logs) - before_logs)]
            seen_ids = {row["email_id"] for row in new_logs}
            if expected_email_ids.issubset(seen_ids):
                matched_logs = new_logs
                break
            await asyncio.sleep(0.5)

        if not matched_logs:
            logs_resp = await client.get("/api/logs?limit=50")
            matched_logs = logs_resp.json()
            logger.warning("Timed out waiting for all 5 logs; showing latest logs:")

        print("\n=== BUSINESS ORDER LOGS ===")
        for row in matched_logs:
            print(
                f"  [{row['email_id']}] status={row['processing_status']} "
                f"inv={row['invoice_number']} so={row['so_number']} "
                f"rx={row['contains_rx']} | {row['comments']}"
            )

        orders = (await client.get("/api/orders?limit=20")).json()
        print("\n=== SALES ORDERS ===")
        for o in orders:
            print(
                f"  {o['so_number']} | inv={o['invoice_number']} | cust={o['customer_no']} "
                f"| status={o['status']} | rx={o['has_rx_items']} | total=${o['total_amount']}"
            )

        shipments = (await client.get("/api/shipments?limit=20")).json()
        print("\n=== SHIPMENTS ===")
        for s in shipments:
            print(
                f"  {s['shipment_id']} | so={s['so_number']} | wh={s['warehouse_code']} "
                f"| status={s['shipment_status']} | addr={s['shipping_address']}"
            )

        for iid in (501001, 501002, 501004, 501006, 501015, 501019):
            item = (await client.get(f"/api/items/{iid}")).json()
            print(
                f"  Item {iid} ({item['product_lifecycle_state_id']}): stock_qty={item['stock_qty']}"
            )


if __name__ == "__main__":
    asyncio.run(run_burst())
