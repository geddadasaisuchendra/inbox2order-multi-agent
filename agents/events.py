"""Redis Pub-Sub channel constants and typed Pydantic event contracts."""

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

CHANNEL_INVOICE_RECEIVED = "events:invoice_received"
CHANNEL_ORDER_VALIDATED = "events:order_validated"
CHANNEL_ORDER_COMPLETED = "events:order_completed"
CHANNEL_ORDER_FAILED = "events:order_failed"
CHANNEL_PATTERN_ALL = "events:*"


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class OrderLineItemEvent(BaseModel):
    item_id: int
    quantity: int


class InvoiceReceivedEvent(BaseModel):
    email_id: str
    sender: str = ""
    subject: str = ""
    attachment_name: str = ""
    attachment_names: list[str] = Field(default_factory=list)
    is_rush: bool = False
    raw_text: str
    markdown_content: str = ""
    received_at: str = Field(default_factory=utcnow_iso)
    retry_count: int = 0
    force_reprocess: bool = False


class OrderValidatedEvent(BaseModel):
    email_id: str
    email_category: Literal["PROCESS", "CUSTOMER_CARE", "JUNK"] = "PROCESS"
    customer_no: int
    bill_to_customer_no: int | None = None
    ship_to_customer_no: int | None = None
    match_confidence: float | None = None
    invoice_number: str
    po_number: str = ""
    source_attachment: str = ""
    same_po_as_attachments: list[str] = Field(default_factory=list)
    items: list[OrderLineItemEvent]
    has_rx_items: bool = False
    is_rush: bool = False
    exception_flags: list[str] = Field(default_factory=list)
    flagged_items_map: dict[str, list[str]] = Field(default_factory=dict)
    validation_notes: str = ""
    retry_count: int = 0


class OrderCompletedEvent(BaseModel):
    email_id: str
    email_category: Literal["PROCESS", "CUSTOMER_CARE", "JUNK"] = "PROCESS"
    customer_no: int
    bill_to_customer_no: int | None = None
    ship_to_customer_no: int | None = None
    match_confidence: float | None = None
    invoice_number: str
    po_number: str = ""
    source_attachment: str = ""
    same_po_as_attachments: list[str] = Field(default_factory=list)
    so_number: str
    shipment_id: str
    order_status: str
    shipment_status: str
    contains_rx: bool = False
    exception_flags: list[str] = Field(default_factory=list)
    flagged_items_map: dict[str, list[str]] = Field(default_factory=dict)
    comments: str = ""


class OrderFailedEvent(BaseModel):
    email_id: str
    email_category: Literal["PROCESS", "CUSTOMER_CARE", "JUNK"] = "PROCESS"
    customer_no: int | None = None
    bill_to_customer_no: int | None = None
    ship_to_customer_no: int | None = None
    match_confidence: float | None = None
    invoice_number: str | None = None
    po_number: str | None = None
    source_attachment: str | None = None
    same_po_as_attachments: list[str] = Field(default_factory=list)
    so_number: str | None = None
    contains_rx: bool = False
    exception_flags: list[str] = Field(default_factory=list)
    flagged_items_map: dict[str, list[str]] = Field(default_factory=dict)
    processing_status: Literal[
        "FAILED_VALIDATION", "MANUAL_REVIEW", "IGNORED_JUNK"
    ] = "FAILED_VALIDATION"
    reason: str
    stage: str
    retry_count: int = 0
    pending_order_payload: dict[str, Any] | None = None
