"""Generate sample invoice emails, PDF attachments, and multi-scenario demo PO PDFs."""

import json
from pathlib import Path
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "sample_invoices"


def _create_invoice_pdf(
    pdf_path: Path,
    *,
    invoice_number: str,
    customer_no: int | None,
    customer_name: str,
    lines: list[tuple[int | str, str, int, str]],
    bill_to_block: list[str] | None = None,
    ship_to_block: list[str] | None = None,
    priority_banner: str | None = None,
) -> None:
    c = canvas.Canvas(str(pdf_path), pagesize=letter)
    _, height = letter
    y = height - 55

    c.setFont("Helvetica-Bold", 16)
    c.drawString(50, y, "PURCHASE ORDER / CUSTOMER INVOICE")
    if priority_banner:
        c.setFont("Helvetica-Bold", 12)
        c.drawRightString(560, y, priority_banner)
    y -= 26

    c.setFont("Helvetica", 11)
    c.drawString(50, y, f"PO / Invoice Number: {invoice_number}")
    y -= 16
    if customer_no is not None:
        c.drawString(50, y, f"Customer No: {customer_no}")
        y -= 16
    c.drawString(50, y, f"Customer Name: {customer_name}")
    y -= 16
    c.drawString(50, y, "Order Date: 2026-12-21")
    y -= 22

    if bill_to_block or ship_to_block:
        start_y = y
        if bill_to_block:
            c.setFont("Helvetica-Bold", 10)
            c.drawString(50, y, "BILL TO:")
            c.setFont("Helvetica", 9.5)
            for idx, line in enumerate(bill_to_block, start=1):
                c.drawString(50, y - idx * 13, line)
        if ship_to_block:
            c.setFont("Helvetica-Bold", 10)
            c.drawString(310, start_y, "SHIP TO:")
            c.setFont("Helvetica", 9.5)
            for idx, line in enumerate(ship_to_block, start=1):
                c.drawString(310, start_y - idx * 13, line)
        max_rows = max(len(bill_to_block or []), len(ship_to_block or []))
        y -= (max_rows + 1) * 14 + 10

    c.setFont("Helvetica-Bold", 11)
    c.drawString(50, y, "Item ID")
    c.drawString(120, y, "Description")
    c.drawString(430, y, "Qty")
    c.drawString(480, y, "Unit Price")
    y -= 8
    c.line(50, y, 560, y)
    y -= 18

    c.setFont("Helvetica", 10)
    for item_id, desc, qty, price in lines:
        c.drawString(50, y, str(item_id))
        c.drawString(120, y, desc[:52])
        c.drawString(430, y, str(qty))
        c.drawString(480, y, price)
        y -= 18

    c.save()


def _create_multi_po_pdf(pdf_path: Path) -> None:
    """Create a single PDF containing two separate Purchase Orders."""
    c = canvas.Canvas(str(pdf_path), pagesize=letter)
    _, height = letter
    y = height - 55

    sections = [
        (
            "PURCHASE ORDER #1 - EXPEDITED",
            "PO-2026-2001",
            200115,
            "APEX WELLNESS & REHAB CENTER",
            ["Apex Wellness & Rehab Center", "742 Evergreen Ter", "Austin, TX 78701"],
            [(501001, "PRO-FIT FOAM ROLLER 36 INCH HIGH DENSITY", 4, "$50.00")],
        ),
        (
            "PURCHASE ORDER #2 - STANDARD",
            "PO-2026-2002",
            200130,
            "SUMMIT PHYSICAL THERAPY GROUP",
            ["Summit Physical Therapy Group", "1850 Oakland Blvd", "Denver, CO 80202"],
            [
                (501002, "CLINICAL DIGITAL THERMOMETER INFRARED", 6, "$50.00"),
                (501004, "CARDIAC AED TRAINER UNIT WITH REMOTE", 2, "$50.00"),
            ],
        ),
    ]

    for title, po_num, cust_no, cust_name, addr_lines, lines in sections:
        c.setFont("Helvetica-Bold", 14)
        c.drawString(50, y, title)
        y -= 20
        c.setFont("Helvetica", 10)
        c.drawString(50, y, f"PO Number: {po_num}   |   Customer No: {cust_no}   |   {cust_name}")
        y -= 14
        c.drawString(50, y, f"Ship To: {', '.join(addr_lines)}")
        y -= 20
        c.setFont("Helvetica-Bold", 10)
        c.drawString(50, y, "Item ID")
        c.drawString(120, y, "Description")
        c.drawString(430, y, "Qty")
        c.drawString(480, y, "Unit Price")
        y -= 6
        c.line(50, y, 560, y)
        y -= 15
        c.setFont("Helvetica", 9.5)
        for item_id, desc, qty, price in lines:
            c.drawString(50, y, str(item_id))
            c.drawString(120, y, desc[:52])
            c.drawString(430, y, str(qty))
            c.drawString(480, y, price)
            y -= 15
        y -= 36

    c.save()


def generate_all(output_dir: Path | None = None) -> list[Path]:
    out = output_dir or SAMPLE_DIR
    out.mkdir(parents=True, exist_ok=True)

    # 1. Valid stocked invoice #1
    pdf1 = out / "invoice_01_stocked.pdf"
    _create_invoice_pdf(
        pdf1,
        invoice_number="INV-2026-1001",
        customer_no=200115,
        customer_name="APEX WELLNESS & REHAB CENTER",
        lines=[
            (501001, "PRO-FIT FOAM ROLLER 36 INCH HIGH DENSITY", 10, "$50.00"),
            (501002, "CLINICAL DIGITAL THERMOMETER INFRARED", 5, "$50.00"),
        ],
    )
    email1 = out / "email_01_stocked_valid.json"
    email1.write_text(
        json.dumps(
            {
                "email_id": "email-001",
                "sender": "orders@apexwellness-demo.com",
                "subject": "Order Invoice INV-2026-1001",
                "attachment_path": pdf1.name,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # 2. Valid stocked invoice #2 (contends on item 501001 with email-001)
    pdf2 = out / "invoice_02_stocked.pdf"
    _create_invoice_pdf(
        pdf2,
        invoice_number="INV-2026-1002",
        customer_no=200130,
        customer_name="SUMMIT PHYSICAL THERAPY GROUP",
        lines=[
            (501001, "PRO-FIT FOAM ROLLER 36 INCH HIGH DENSITY", 15, "$50.00"),
            (501004, "CARDIAC AED TRAINER UNIT WITH REMOTE", 3, "$50.00"),
        ],
    )
    email2 = out / "email_02_stocked_valid.json"
    email2.write_text(
        json.dumps(
            {
                "email_id": "email-002",
                "sender": "purchasing@summitpt-demo.org",
                "subject": "Urgent PO INV-2026-1002",
                "attachment_path": pdf2.name,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # 3. (RX) + DIRECT DELIVERY invoice
    pdf3 = out / "invoice_03_rx_direct.pdf"
    _create_invoice_pdf(
        pdf3,
        invoice_number="INV-2026-1003",
        customer_no=200145,
        customer_name="HARBORVIEW SCHOOL DISTRICT",
        lines=[
            (501015, "BLOOD GLUCOSE MONITORING STARTER KIT (RX)", 4, "$50.00"),
            (501006, "DIGITAL AUDIOMETER SCREENING HEADSET", 2, "$50.00"),
        ],
    )
    email3 = out / "email_03_rx_direct_delivery.json"
    email3.write_text(
        json.dumps(
            {
                "email_id": "email-003",
                "sender": "procurement@harborviewsd-demo.edu",
                "subject": "Medical & Screening Order INV-2026-1003",
                "attachment_path": pdf3.name,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # 4. OBSOLETE item invoice
    pdf4 = out / "invoice_04_obsolete.pdf"
    _create_invoice_pdf(
        pdf4,
        invoice_number="INV-2026-1004",
        customer_no=200160,
        customer_name="PINECREST MEDICAL SUPPLIES INC",
        lines=[
            (501019, "LEGACY MANUAL SPHYGMOMANOMETER (DISCONTINUED)", 2, "$50.00"),
        ],
    )
    email4 = out / "email_04_obsolete_item.json"
    email4.write_text(
        json.dumps(
            {
                "email_id": "email-004",
                "sender": "ap@pinecrestmed-demo.com",
                "subject": "Supply Reorder INV-2026-1004",
                "attachment_path": pdf4.name,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # 5. Corrupt PDF attachment
    pdf5 = out / "invoice_05_corrupt.pdf"
    pdf5.write_bytes(b"%PDF-1.4\n%%CORRUPT_TRUNCATED_STREAM_BYTES\x00\xff")
    email5 = out / "email_05_corrupt_attachment.json"
    email5.write_text(
        json.dumps(
            {
                "email_id": "email-005",
                "sender": "orders@blueridge-demo.org",
                "subject": "Invoice Attachment Broken",
                "attachment_path": pdf5.name,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Additional standalone demo PDFs (for manual upload / Gmail attachment testing)
    _create_invoice_pdf(
        out / "sample_po_rush_rx_obsolete.pdf",
        invoice_number="PO-2026-3001",
        customer_no=200145,
        customer_name="HARBORVIEW SCHOOL DISTRICT",
        priority_banner="PRIORITY: RUSH / EXPEDITE",
        bill_to_block=["Harborview School District", "400 Coastal Highway", "Seattle, WA 98101"],
        ship_to_block=["Harborview Health Services", "400 Coastal Hwy", "Seattle, WA 98101"],
        lines=[
            (501015, "BLOOD GLUCOSE MONITORING STARTER KIT (RX)", 3, "$50.00"),
            (501029, "CLINICAL SYRINGE DISPENSER PACK (RX)", 2, "$50.00"),
            (501019, "LEGACY MANUAL SPHYGMOMANOMETER (OBSOLETE)", 1, "$50.00"),
        ],
    )

    _create_multi_po_pdf(out / "sample_po_multi_order.pdf")

    _create_invoice_pdf(
        out / "sample_po_fuzzy_address_999.pdf",
        invoice_number="PO-2026-3002",
        customer_no=None,
        customer_name="Apex Wellness & Rehab",
        bill_to_block=["Apex Wellness & Rehab", "742 Evergreen Terrace", "Austin, TX 78701"],
        ship_to_block=["Apex Wellness & Rehab", "742 Evergreen Ter", "Austin, TX 78701"],
        lines=[
            (501001, "PRO-FIT FOAM ROLLER 36 INCH HIGH DENSITY", 5, "$50.00"),
            (999001, "CUSTOM PROMOTIONAL WELLNESS KIT (999)", 1, "$50.00"),
        ],
    )

    return [email1, email2, email3, email4, email5]


if __name__ == "__main__":
    files = generate_all()
    print(f"Generated {len(files)} sample email manifests + PDF attachments in {SAMPLE_DIR}")
