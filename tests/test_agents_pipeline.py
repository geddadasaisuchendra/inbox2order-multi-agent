"""End-to-end tests for the 4-agent Redis Pub-Sub + LangGraph pipeline."""

import asyncio
from pathlib import Path
import re

import pytest
from httpx import AsyncClient

from agents.bus import InMemoryEventBus
from agents.email_monitor import EmailMonitorAgent, extract_attachment_bytes
from agents.extraction_agent import ExtractionValidationAgent
from agents.supervisor_agent import SupervisorLoggerAgent
from agents.warehouse_agent import WarehouseShipmentAgent
from app.config import Settings
from app.schemas import InvoiceLineExtracted, InvoiceSchema
from scripts.generate_samples import generate_all


def _mock_llm_parse_invoice(raw_text: str) -> InvoiceSchema:
    """Deterministic test double simulating Groq structured output on Docling Markdown."""
    inv_match = re.search(r"Invoice Number:\s*(\S+)", raw_text)
    cust_match = re.search(r"Customer No:\s*(\d+)", raw_text)
    if not inv_match or not cust_match:
        raise ValueError("Could not find Invoice Number or Customer No")

    items: list[InvoiceLineExtracted] = []
    for line in raw_text.splitlines():
        # Match Docling Markdown table rows: | 501001 | DESCRIPTION | 10 | $50.00 |
        md_match = re.match(
            r"^\|\s*(501\d{3})\s*\|\s*.+?\s*\|\s*(\d+)\s*\|\s*\$\d+\.\d{2}\s*\|$",
            line.strip(),
        )
        if md_match:
            items.append(
                InvoiceLineExtracted(
                    item_id=int(md_match.group(1)), quantity=int(md_match.group(2))
                )
            )
            continue

        # Fallback for plain text rows
        txt_match = re.match(r"^\s*(501\d{3})\s+.+?\s+(\d+)\s+\$\d+\.\d{2}\s*$", line)
        if txt_match:
            items.append(
                InvoiceLineExtracted(
                    item_id=int(txt_match.group(1)), quantity=int(txt_match.group(2))
                )
            )

    if not items:
        raise ValueError("No line items found in invoice")

    return InvoiceSchema(
        customer_no=int(cust_match.group(1)),
        invoice_number=inv_match.group(1),
        items=items,
    )


@pytest.mark.asyncio
async def test_five_email_burst_end_to_end(api_client: AsyncClient, tmp_path: Path) -> None:
    sample_dir = tmp_path / "samples"
    email_files = generate_all(sample_dir)

    bus = InMemoryEventBus()
    settings = Settings(
        llm_concurrency_limit=2,
        llm_pacing_seconds=0.01,
        agent_max_iterations=5,
        supervisor_order_timeout_seconds=10.0,
        supervisor_max_retries=1,
    )

    async def _extractor(raw_text: str) -> InvoiceSchema:
        return _mock_llm_parse_invoice(raw_text)

    monitor = EmailMonitorAgent(bus=bus)
    extraction = ExtractionValidationAgent(
        bus=bus, settings=settings, http_client=api_client, extractor=_extractor
    )
    warehouse = WarehouseShipmentAgent(
        bus=bus, settings=settings, http_client=api_client
    )
    supervisor = SupervisorLoggerAgent(
        bus=bus, settings=settings, http_client=api_client
    )

    stop_event = asyncio.Event()
    worker_tasks = [
        asyncio.create_task(supervisor.run(stop_event=stop_event)),
        asyncio.create_task(extraction.run(stop_event=stop_event)),
        asyncio.create_task(warehouse.run(stop_event=stop_event)),
    ]
    await asyncio.sleep(0.05)

    try:
        ingest_channels = await monitor.ingest_burst(email_files)
        assert ingest_channels.count("events:invoice_received") == 4
        assert ingest_channels.count("events:order_failed") == 1

        # Wait until all 5 email IDs appear in business_order_logs
        expected = {"email-001", "email-002", "email-003", "email-004", "email-005"}
        logs = []
        for _ in range(300):
            resp = await api_client.get("/api/logs?limit=50")
            logs = resp.json()
            if expected.issubset({row["email_id"] for row in logs}):
                break
            await asyncio.sleep(0.05)

        by_email = {row["email_id"]: row for row in logs}
        assert set(by_email.keys()) == expected

        # Verify each business outcome
        assert by_email["email-001"]["processing_status"] == "SUCCESS"
        assert by_email["email-001"]["contains_rx"] is False

        assert by_email["email-002"]["processing_status"] == "SUCCESS"
        assert by_email["email-002"]["contains_rx"] is False

        assert by_email["email-003"]["processing_status"] == "MANUAL_REVIEW"
        assert by_email["email-003"]["contains_rx"] is True
        assert "RX" in by_email["email-003"]["exception_flags"]
        assert "RX items: 501015" in by_email["email-003"]["comments"]

        assert by_email["email-004"]["processing_status"] == "MANUAL_REVIEW"
        assert "OBSOLETE" in by_email["email-004"]["exception_flags"]
        assert "Obsolete items: 501019" in by_email["email-004"]["comments"]

        assert by_email["email-005"]["processing_status"] == "FAILED_VALIDATION"
        assert "Invalid PDF attachment" in by_email["email-005"]["comments"]

        # Verify overlapping stock deductions: 501001 had 100 - 10 (email-001) - 15 (email-002) = 75
        assert (await api_client.get("/api/items/501001")).json()["stock_qty"] == 75
        assert (await api_client.get("/api/items/501002")).json()["stock_qty"] == 95
        assert (await api_client.get("/api/items/501004")).json()["stock_qty"] == 97
        assert (await api_client.get("/api/items/501015")).json()["stock_qty"] == 100
        assert (await api_client.get("/api/items/501006")).json()["stock_qty"] == 100
    finally:
        stop_event.set()
        for task in worker_tasks:
            task.cancel()
        await asyncio.gather(*worker_tasks, return_exceptions=True)
        await bus.close()


@pytest.mark.asyncio
async def test_supervisor_routes_repeated_llm_failure_to_manual_review(
    api_client: AsyncClient,
) -> None:
    bus = InMemoryEventBus()
    settings = Settings(
        llm_concurrency_limit=1,
        llm_pacing_seconds=0.0,
        agent_max_iterations=5,
        supervisor_max_retries=1,
    )

    attempts = {"count": 0}

    async def _always_rate_limited(_: str) -> InvoiceSchema:
        attempts["count"] += 1
        raise RuntimeError("429 rate limit exceeded")

    monitor = EmailMonitorAgent(bus=bus)
    extraction = ExtractionValidationAgent(
        bus=bus, settings=settings, http_client=api_client, extractor=_always_rate_limited
    )
    supervisor = SupervisorLoggerAgent(
        bus=bus, settings=settings, http_client=api_client
    )

    stop_event = asyncio.Event()
    worker_tasks = [
        asyncio.create_task(supervisor.run(stop_event=stop_event)),
        asyncio.create_task(extraction.run(stop_event=stop_event)),
    ]
    await asyncio.sleep(0.05)

    try:
        await monitor.ingest_email_dict(
            {
                "email_id": "email-rate-limit",
                "body_text": "Invoice Number: INV-RL-1\nCustomer No: 200115\n501001 1",
            }
        )

        logs = []
        for _ in range(100):
            logs = (await api_client.get("/api/logs?email_id=email-rate-limit")).json()
            if logs:
                break
            await asyncio.sleep(0.05)

        assert len(logs) == 1
        assert logs[0]["processing_status"] == "MANUAL_REVIEW"
        # Initial attempt (2 inner LangGraph tries) + 1 supervisor retry (2 inner tries) = 4
        assert attempts["count"] == 4
    finally:
        stop_event.set()
        for task in worker_tasks:
            task.cancel()
        await asyncio.gather(*worker_tasks, return_exceptions=True)
        await bus.close()


@pytest.mark.asyncio
async def test_live_mailbox_bytes_ingestion(tmp_path: Path) -> None:
    sample_dir = tmp_path / "samples"
    generate_all(sample_dir)

    bus = InMemoryEventBus()
    monitor = EmailMonitorAgent(bus=bus)

    valid_pdf_bytes = (sample_dir / "invoice_01_stocked.pdf").read_bytes()
    corrupt_pdf_bytes = (sample_dir / "invoice_05_corrupt.pdf").read_bytes()

    ch_ok = await monitor.ingest_attachment_bytes(
        email_id="live-msg-1",
        sender="buyer@clinic.org",
        subject="PO 1001",
        attachment_name="invoice_01_stocked.pdf",
        attachment_bytes=valid_pdf_bytes,
    )
    ch_bad = await monitor.ingest_attachment_bytes(
        email_id="live-msg-2",
        sender="buyer@clinic.org",
        subject="Bad PDF",
        attachment_name="invoice_05_corrupt.pdf",
        attachment_bytes=corrupt_pdf_bytes,
    )

    assert ch_ok == "events:invoice_received"
    assert ch_bad == "events:order_failed"

    markdown = extract_attachment_bytes(
        "invoice_01_stocked.pdf", valid_pdf_bytes, converter=monitor.converter
    )
    assert re.search(r"\|\s*501001\s*\|", markdown)
    assert "INV-2026-1001" in markdown

    # Verify the second EmailMonitorAgent reuses the cached startup DocumentConverter
    monitor2 = EmailMonitorAgent(bus=bus)
    assert monitor2.converter is monitor.converter
    await bus.close()


def test_settings_llm_env_fallback() -> None:
    s = Settings(
        groq_api_key="",
        llm_api_key="gsk_demo_key",
        llm_model="openai/gpt-oss-120b",
        llm_base_url="https://api.groq.com/openai/v1",
    )
    assert s.effective_groq_api_key == "gsk_demo_key"
    assert s.effective_groq_model == "openai/gpt-oss-120b"
    assert s.effective_groq_base_url == "https://api.groq.com"
