"""Pydantic v2 schemas for API requests/responses, triage, and multi-PO LLM extraction."""

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ---------------------------------------------------------------------------
# LLM Triage & Multi-PO Structured Extraction Schemas
# ---------------------------------------------------------------------------


EmailCategoryType = Literal["PROCESS", "CUSTOMER_CARE", "JUNK"]


class EmailTriageResult(BaseModel):
    """Fast email triage classification output from openai/gpt-oss-20b."""

    category: EmailCategoryType = Field(
        ...,
        description="PROCESS for purchase orders/invoices, CUSTOMER_CARE for inquiries/returns, JUNK for spam/security alerts",
    )
    is_rush: bool = Field(
        default=False,
        description="True if subject/body mentions RUSH, URGENT, HIGH PRIORITY, EXPEDITE, NEXT DAY, or OVERNIGHT",
    )
    reason: str = Field(..., description="Brief 1-line explanation for the triage decision")


class InvoiceLine(BaseModel):
    """Single item line extracted from a purchase order / invoice document."""

    item_id: str | None = Field(default=None, description="Item ID / SKU on document")
    description: str = Field(..., min_length=1, description="Item description")
    quantity: int = Field(..., gt=0, description="Ordered positive integer quantity")
    unit_price: float | None = Field(default=None, description="Unit price if present")
    is_rx_on_doc: bool = Field(default=False, description="True if line explicitly marked RX")
    is_supplemental_on_doc: bool = Field(
        default=False, description="True if line explicitly marked supplemental"
    )


class PurchaseOrder(BaseModel):
    """Single PO extracted from an attachment (never merged across attachments)."""

    po_number: str = Field(..., min_length=1, description="PO or invoice reference number")
    source_attachment: str = Field(
        ..., min_length=1, description="Exact attachment filename or 'Email Body' this PO came from"
    )
    same_po_as_attachments: list[str] = Field(
        default_factory=list,
        description="Other attachment filenames in the same email referencing this same po_number",
    )
    is_rush_on_doc: bool = Field(
        default=False,
        description="True if PO header/notes specify rush, urgent, expedite, or overnight shipping",
    )
    customer_no: int | None = Field(
        default=None, description="Explicit numeric Customer No if printed on the document"
    )
    bill_to_name: str | None = None
    bill_to_address: str | None = None
    bill_to_city: str | None = None
    bill_to_state: str | None = None
    bill_to_zip: str | None = None
    ship_to_name: str | None = None
    ship_to_address: str | None = None
    ship_to_city: str | None = None
    ship_to_state: str | None = None
    ship_to_zip: str | None = None
    items: list[InvoiceLine] = Field(..., min_length=1)

    @field_validator("po_number", "source_attachment")
    @classmethod
    def strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field cannot be blank")
        return cleaned


class EmailOrderBatch(BaseModel):
    """Structured multi-PO output from openai/gpt-oss-120b."""

    orders: list[PurchaseOrder] = Field(default_factory=list)


# Legacy single-invoice helper kept for backward-compatible unit helpers
class InvoiceLineExtracted(BaseModel):
    item_id: int = Field(..., gt=0)
    quantity: int = Field(..., gt=0)


class InvoiceSchema(BaseModel):
    customer_no: int = Field(..., gt=0)
    invoice_number: str = Field(..., min_length=1)
    items: list[InvoiceLineExtracted] = Field(..., min_length=1)

    @field_validator("invoice_number")
    @classmethod
    def strip_invoice_number(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("invoice_number cannot be blank")
        return cleaned


# ---------------------------------------------------------------------------
# Master Data & Fuzzy Customer Matching Schemas
# ---------------------------------------------------------------------------


class CustomerOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    customer_no: int
    customer_name: str
    street_address: str | None = None
    city: str | None = None
    state: str | None = None
    zip_code: str | None = None
    country: str | None = None
    customer_phone: str | None = None
    customer_email: str | None = None
    updated_at: datetime | None = None


class CustomerMatchRequest(BaseModel):
    name: str | None = None
    address: str | None = None
    city: str | None = None
    state: str | None = None
    zip_code: str | None = None


class CustomerMatchCandidate(BaseModel):
    customer_no: int
    customer_name: str
    street_address: str | None = None
    city: str | None = None
    state: str | None = None
    zip_code: str | None = None
    score: float
    confidence: float
    street_number_mismatch: bool = False


class CustomerMatchResponse(BaseModel):
    matched_customer_no: int | None = None
    confidence: float = 0.0
    needs_manual_review: bool = False
    reason: str = ""
    candidates: list[CustomerMatchCandidate] = []


class ItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    item_id: int
    item_description: str
    product_lifecycle_state_id: str
    default_warehouse_code: str | None = None
    essential_product_flag: bool
    item_category_description: str | None = None
    item_category: str | None = None
    stock_qty: int
    unit_price: Decimal
    is_rx: bool = False
    is_obsolete: bool = False
    is_supplemental: bool = False
    supplemental_item_id: int | None = None
    is_superseded: bool = False
    superseded_items: int | None = None
    updated_at: datetime | None = None


# ---------------------------------------------------------------------------
# Order & Shipment API Schemas
# ---------------------------------------------------------------------------


class OrderLineCreate(BaseModel):
    item_id: int = Field(..., gt=0)
    quantity: int = Field(..., gt=0)


class OrderCreateRequest(BaseModel):
    customer_no: int = Field(..., gt=0)
    bill_to_customer_no: int | None = Field(default=None, gt=0)
    ship_to_customer_no: int | None = Field(default=None, gt=0)
    invoice_number: str = Field(..., min_length=1, max_length=64)
    po_number: str | None = Field(default=None, max_length=64)
    email_id: str | None = Field(default=None, max_length=128)
    source_attachment: str | None = Field(default=None, max_length=255)
    exception_flags: list[str] = Field(default_factory=list)
    flagged_items_map: dict[str, list[str]] = Field(default_factory=dict)
    items: list[OrderLineCreate] = Field(..., min_length=1)
    comments: str | None = None


class OrderLineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    line_id: int
    so_number: str
    line_number: int
    item_id: int
    item_description: str | None = None
    quantity: int
    unit_price: Decimal
    line_total: Decimal
    fulfillment_type: str


class ShipmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    shipment_id: str
    so_number: str
    warehouse_code: str
    shipping_address: str
    shipment_status: str
    created_at: datetime


class ShipmentOrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    shipment_id: str
    so_number: str
    warehouse_code: str
    shipping_address: str
    shipment_status: str
    created_at: datetime
    po_number: str | None = None
    invoice_number: str | None = None
    order_status: str | None = None
    customer_no: int | None = None
    customer_name: str | None = None
    has_rx_items: bool = False
    exception_flags: list[str] = []
    total_amount: Decimal | None = None


class OrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    so_number: str
    customer_no: int
    bill_to_customer_no: int | None = None
    ship_to_customer_no: int | None = None
    invoice_number: str
    po_number: str | None = None
    email_id: str | None = None
    source_attachment: str | None = None
    order_date: datetime
    status: str
    has_rx_items: bool
    exception_flags: list[str] = []
    flagged_items_map: dict[str, list[str]] = {}
    total_amount: Decimal
    comments: str | None = None
    customer: CustomerOut | None = None
    lines: list[OrderLineOut] = []
    shipments: list[ShipmentOut] = []


# ---------------------------------------------------------------------------
# Business Audit Log Schemas
# ---------------------------------------------------------------------------


ProcessingStatusType = Literal[
    "SUCCESS", "MANUAL_REVIEW", "FAILED_VALIDATION", "IGNORED_JUNK"
]


class BusinessLogCreate(BaseModel):
    email_id: str = Field(..., min_length=1, max_length=128)
    email_category: EmailCategoryType = "PROCESS"
    invoice_number: str | None = Field(default=None, max_length=64)
    po_number: str | None = Field(default=None, max_length=64)
    source_attachment: str | None = Field(default=None, max_length=255)
    same_po_as_attachments: list[str] = Field(default_factory=list)
    so_number: str | None = Field(default=None, max_length=32)
    customer_no: int | None = None
    bill_to_customer_no: str | None = Field(default=None, max_length=64)
    ship_to_customer_no: str | None = Field(default=None, max_length=64)
    match_confidence: float | None = None
    contains_rx: bool = False
    exception_flags: list[str] = Field(default_factory=list)
    flagged_items_map: dict[str, list[str]] = Field(default_factory=dict)
    processing_status: ProcessingStatusType
    comments: str | None = None
    pending_order_payload: dict[str, Any] | None = None
    raw_email_event: dict[str, Any] | None = None


class BusinessLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    log_id: int
    email_id: str
    email_category: str = "PROCESS"
    invoice_number: str | None = None
    po_number: str | None = None
    source_attachment: str | None = None
    same_po_as_attachments: list[str] = []
    so_number: str | None = None
    customer_no: int | None = None
    bill_to_customer_no: str | None = None
    ship_to_customer_no: str | None = None
    match_confidence: float | None = None
    contains_rx: bool = False
    exception_flags: list[str] = []
    flagged_items_map: dict[str, list[str]] = {}
    processing_status: str
    order_status: str | None = None
    comments: str | None = None
    pending_order_payload: dict[str, Any] | None = None
    has_retry_payload: bool = False
    created_at: datetime


class LogResolveRequest(BaseModel):
    customer_no: int | None = None


class LogRetryResponse(BaseModel):
    log_id: int
    status: str
    mode: str
    detail: str
    so_number: str | None = None


class BurstTestResponse(BaseModel):
    status: str
    published_count: int
    channels: list[str]


# ---------------------------------------------------------------------------
# Connected Mailboxes Schemas (raw tokens never serialized)
# ---------------------------------------------------------------------------


class ConnectedMailboxOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    mailbox_id: int
    email_address: str
    display_name: str | None = None
    is_active: bool
    last_polled_at: datetime | None = None
    expires_at: datetime
    created_at: datetime
