"""Tests for fuzzy customer matching, email triage, multi-format parsing, multi-PO, and 5-flag tagging."""

import asyncio
from pathlib import Path

import pandas as pd
import pytest
from httpx import AsyncClient

from agents.bus import InMemoryEventBus
from agents.email_monitor import EmailMonitorAgent, extract_attachment_bytes
from agents.extraction_agent import ExtractionValidationAgent
from agents.supervisor_agent import SupervisorLoggerAgent
from agents.warehouse_agent import WarehouseShipmentAgent
from app.config import Settings
from app.schemas import EmailOrderBatch, EmailTriageResult, InvoiceLine, PurchaseOrder
from app.services.customer_matcher import normalize_address
from app.services.exception_rules import format_exception_comments
from scripts.generate_samples import generate_all


def test_normalize_address_and_exception_comments() -> None:
    norm = normalize_address("742 Evergreen Ter., Ste 4B, N. Austin 78701-2314")
    assert norm.street_number == "742"
    assert norm.zip5 == "78701"
    assert "suite" in norm.normalized_text
    assert "north" in norm.normalized_text

    norm_st = normalize_address("1850 Oakland Blvd")
    assert norm_st.street_number == "1850"
    assert "boulevard" in norm_st.normalized_text

    msg = format_exception_comments(
        {"RX": ["123", "124", "245"], "OBSOLETE": ["701"], "999": ["99901"], "SUPPLEMENTAL": ["552"]},
        is_rush=True,
    )
    assert (
        msg
        == "HIGH/RUSH order | RX items: 123, 124, 245 | Obsolete items: 701 | 999 items: 99901 | Supplemental items: 552"
    )


@pytest.mark.asyncio
async def test_fuzzy_customer_matching_and_street_number_safety(api_client: AsyncClient) -> None:
    # 1. Abbreviated address with matching ZIP -> auto-assigns 200115
    resp_ok = await api_client.post(
        "/api/customers/match",
        json={
            "name": "Apex Wellness & Rehab",
            "address": "742 Evergreen Ter",
            "city": "Austin",
            "state": "TX",
            "zip_code": "78701",
        },
    )
    assert resp_ok.status_code == 200
    data_ok = resp_ok.json()
    assert data_ok["matched_customer_no"] == 200115
    assert data_ok["needs_manual_review"] is False
    assert data_ok["confidence"] >= 0.85

    # 2. City/State fallback when ZIP is OCR-garbled
    resp_fallback = await api_client.post(
        "/api/customers/match",
        json={
            "name": "Summit Physical Therapy",
            "address": "1850 Oakland Boulevard",
            "city": "Denver",
            "state": "CO",
            "zip_code": "00000",
        },
    )
    assert resp_fallback.status_code == 200
    assert resp_fallback.json()["matched_customer_no"] == 200130

    # 3. Exact digit safety check: wrong street number (744 vs 742) caps confidence at 0.70
    resp_bad_num = await api_client.post(
        "/api/customers/match",
        json={
            "name": "Apex Wellness & Rehab Center",
            "address": "744 Evergreen Terrace",
            "city": "Austin",
            "state": "TX",
            "zip_code": "78701",
        },
    )
    assert resp_bad_num.status_code == 200
    data_bad = resp_bad_num.json()
    assert data_bad["matched_customer_no"] is None
    assert data_bad["needs_manual_review"] is True
    assert data_bad["confidence"] <= 0.70
    assert len(data_bad["candidates"]) >= 1
    assert data_bad["candidates"][0]["street_number_mismatch"] is True


@pytest.mark.asyncio
async def test_email_triage_multi_format_bundle_and_multi_po(
    api_client: AsyncClient, tmp_path: Path
) -> None:
    sample_dir = tmp_path / "samples"
    generate_all(sample_dir)

    # Create an Excel (.xlsx) and CSV (.csv) attachment
    xlsx_path = sample_dir / "Line_Items.xlsx"
    pd.DataFrame(
        [
            {"ItemID": "99901", "Description": "Custom Promo Kit", "Qty": 1},
            {"ItemID": "501015", "Description": "BLOOD GLUCOSE STARTER KIT (RX)", "Qty": 2},
            {"ItemID": "501001", "Description": "PRO-FIT FOAM ROLLER (SUPPLEMENTAL)", "Qty": 3},
        ]
    ).to_excel(xlsx_path, index=False)

    csv_path = sample_dir / "notes.csv"
    pd.DataFrame([{"PO": "PO-9001", "Priority": "RUSH"}]).to_csv(csv_path, index=False)

    xlsx_md = extract_attachment_bytes("Line_Items.xlsx", xlsx_path.read_bytes())
    assert "99901" in xlsx_md
    assert "#### Sheet:" in xlsx_md

    csv_md = extract_attachment_bytes("notes.csv", csv_path.read_bytes())
    assert "PO-9001" in csv_md

    bus = InMemoryEventBus()
    settings = Settings(
        llm_concurrency_limit=2,
        llm_pacing_seconds=0.0,
        agent_max_iterations=5,
        docling_do_ocr=False,
    )

    async def _triage(*, sender: str, subject: str, body_preview: str, attachment_filenames: list[str]) -> EmailTriageResult:
        if "security alert" in subject.lower():
            return EmailTriageResult(category="JUNK", is_rush=False, reason="Security alert notification")
        if "where is my order" in subject.lower():
            return EmailTriageResult(category="CUSTOMER_CARE", is_rush=False, reason="Customer inquiry with no PO")
        return EmailTriageResult(
            category="PROCESS",
            is_rush=("urgent" in subject.lower() or "rush" in subject.lower()),
            reason="Purchase order attachments detected",
        )

    async def _multi_po_extractor(raw_text: str) -> EmailOrderBatch:
        assert "### Email Body" in raw_text
        assert "### Attachment 1: invoice_01_stocked.pdf" in raw_text
        assert "### Attachment 2: Line_Items.xlsx" in raw_text
        return EmailOrderBatch(
            orders=[
                PurchaseOrder(
                    po_number="PO-9001",
                    source_attachment="invoice_01_stocked.pdf",
                    same_po_as_attachments=["Line_Items.xlsx"],
                    is_rush_on_doc=True,
                    bill_to_name="Apex Wellness & Rehab",
                    bill_to_address="742 Evergreen Ter",
                    bill_to_city="Austin",
                    bill_to_state="TX",
                    bill_to_zip="78701",
                    ship_to_name="Apex Wellness & Rehab",
                    ship_to_address="742 Evergreen Ter",
                    ship_to_city="Austin",
                    ship_to_state="TX",
                    ship_to_zip="78701",
                    items=[InvoiceLine(item_id="501001", description="PRO-FIT FOAM ROLLER", quantity=2)],
                ),
                PurchaseOrder(
                    po_number="PO-9001",
                    source_attachment="Line_Items.xlsx",
                    same_po_as_attachments=["invoice_01_stocked.pdf"],
                    customer_no=200115,
                    items=[
                        InvoiceLine(item_id="99901", description="Custom 999 Item", quantity=1),
                        InvoiceLine(item_id="501015", description="BLOOD GLUCOSE (RX)", quantity=2, is_rx_on_doc=True),
                        InvoiceLine(item_id="501001", description="FOAM ROLLER", quantity=1, is_supplemental_on_doc=True),
                    ],
                ),
            ]
        )

    monitor = EmailMonitorAgent(bus=bus, settings=settings, triage_fn=_triage)
    extraction = ExtractionValidationAgent(
        bus=bus, settings=settings, http_client=api_client, extractor=_multi_po_extractor
    )
    warehouse = WarehouseShipmentAgent(bus=bus, settings=settings, http_client=api_client)
    supervisor = SupervisorLoggerAgent(bus=bus, settings=settings, http_client=api_client)

    stop_event = asyncio.Event()
    tasks = [
        asyncio.create_task(supervisor.run(stop_event=stop_event)),
        asyncio.create_task(extraction.run(stop_event=stop_event)),
        asyncio.create_task(warehouse.run(stop_event=stop_event)),
    ]
    await asyncio.sleep(0.05)

    try:
        # 1. JUNK email
        ch_junk = await monitor.ingest_email_dict(
            {
                "email_id": "email-junk-1",
                "sender": "no-reply@accounts.google.com",
                "subject": "Security alert for your account",
                "body_text": "New sign-in detected.",
            }
        )
        assert ch_junk == "events:order_failed"

        # 2. CUSTOMER_CARE email
        ch_cc = await monitor.ingest_email_dict(
            {
                "email_id": "email-care-1",
                "sender": "buyer@clinic.org",
                "subject": "Where is my order?",
                "body_text": "Please check tracking.",
            }
        )
        assert ch_cc == "events:order_failed"

        # 3. Multi-attachment RUSH email producing 2 linked POs
        ch_proc = await monitor.ingest_email_dict(
            {
                "email_id": "email-multi-po-1",
                "sender": "orders@apexwellness-demo.com",
                "subject": "URGENT Order PO-9001",
                "body_text": "Please rush PO-9001 across both attached files.",
                "attachment_paths": ["invoice_01_stocked.pdf", "Line_Items.xlsx"],
            },
            base_dir=sample_dir,
        )
        assert ch_proc == "events:invoice_received"

        logs = []
        for _ in range(300):
            logs = (await api_client.get("/api/logs?limit=50")).json()
            if len(logs) >= 4:
                break
            await asyncio.sleep(0.05)

        assert len(logs) == 4
        by_key = {(r["email_id"], r.get("source_attachment")): r for r in logs}

        junk_log = by_key[("email-junk-1", None)]
        assert junk_log["email_category"] == "JUNK"
        assert junk_log["processing_status"] == "IGNORED_JUNK"

        care_log = by_key[("email-care-1", None)]
        assert care_log["email_category"] == "CUSTOMER_CARE"
        assert care_log["processing_status"] == "MANUAL_REVIEW"

        # PO-9001 from PDF: HIGH/RUSH only -> SUCCESS with HIGH/RUSH flag & linked attachment
        pdf_log = by_key[("email-multi-po-1", "invoice_01_stocked.pdf")]
        assert pdf_log["processing_status"] == "SUCCESS"
        assert pdf_log["po_number"] == "PO-9001"
        assert pdf_log["same_po_as_attachments"] == ["Line_Items.xlsx"]
        assert pdf_log["exception_flags"] == ["HIGH/RUSH"]
        assert pdf_log["bill_to_customer_no"] == "200115"
        assert pdf_log["match_confidence"] >= 0.85

        # PO-9001 from Excel: HIGH/RUSH + RX + 999 + SUPPLEMENTAL -> MANUAL_REVIEW
        xlsx_log = by_key[("email-multi-po-1", "Line_Items.xlsx")]
        assert xlsx_log["processing_status"] == "MANUAL_REVIEW"
        assert xlsx_log["po_number"] == "PO-9001"
        assert xlsx_log["same_po_as_attachments"] == ["invoice_01_stocked.pdf"]
        assert set(xlsx_log["exception_flags"]) == {"HIGH/RUSH", "RX", "999", "SUPPLEMENTAL"}
        assert xlsx_log["flagged_items_map"]["999"] == ["99901"]
        assert xlsx_log["flagged_items_map"]["RX"] == ["501015"]
        assert xlsx_log["flagged_items_map"]["SUPPLEMENTAL"] == ["501001"]
        assert "HIGH/RUSH order" in xlsx_log["comments"]
        assert "999 items: 99901" in xlsx_log["comments"]
    finally:
        stop_event.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await bus.close()


def test_scanned_image_only_pdf_extraction(tmp_path: Path) -> None:
    """Verify image-only scanned PDFs extract PO/item text cleanly when do_ocr=True."""
    import io
    import pypdfium2 as pdfium
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    from agents.email_monitor import _ocr_pdf_pages_fallback, get_docling_converter

    src = pdfium.PdfDocument("sample_invoices/PO-27-02045.pdf")
    try:
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=letter)
        for i in range(len(src)):
            pil_img = src[i].render(scale=150 / 72).to_pil()
            img_b = io.BytesIO()
            pil_img.save(img_b, format="JPEG", quality=85)
            img_b.seek(0)
            c.drawImage(ImageReader(img_b), 0, 0, width=letter[0], height=letter[1])
            c.showPage()
        c.save()
        scan_pdf_bytes = buf.getvalue()
    finally:
        src.close()

    conv = get_docling_converter(do_ocr=True)
    extracted = extract_attachment_bytes(
        "PO-27-02045-scan.pdf", scan_pdf_bytes, converter=conv, do_ocr=True
    )
    assert "PO-27-02045" in extracted
    assert "APEX WELLNESS" in extracted.upper()

    fallback_extracted = _ocr_pdf_pages_fallback(scan_pdf_bytes)
    assert "PO-27-02045" in fallback_extracted
