"""SQLAlchemy ORM models for the Order & Warehouse Automation System."""

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    Sequence,
    String,
    Text,
    func,
    inspect as sa_inspect,
    false as sa_false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# PostgreSQL sequences for concurrent-safe order and shipment IDs
so_number_seq = Sequence("so_number_seq", start=10001, increment=1, metadata=Base.metadata)
shipment_id_seq = Sequence("shipment_id_seq", start=10001, increment=1, metadata=Base.metadata)


def utcnow() -> datetime:
    """Return naive UTC timestamp for consistent DB storage."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utcnow_aware() -> datetime:
    """Return timezone-aware UTC timestamp for DateTime(timezone=True) columns."""
    return datetime.now(timezone.utc)


class Customer(Base):
    """Master data table matching Dummy_Customer_Data.xlsx (sheet: Customers)."""

    __tablename__ = "customers"

    customer_no: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False, index=True
    )
    customer_name: Mapped[str] = mapped_column(String(255), nullable=False)
    street_address: Mapped[str | None] = mapped_column(String(255), nullable=True)
    city: Mapped[str | None] = mapped_column(String(120), nullable=True)
    state: Mapped[str | None] = mapped_column(String(60), nullable=True)
    zip_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    country: Mapped[str | None] = mapped_column(String(64), nullable=True)
    customer_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    customer_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=True
    )

    sales_orders: Mapped[list["SalesOrderHeader"]] = relationship(
        back_populates="customer",
        foreign_keys="[SalesOrderHeader.customer_no]",
        lazy="selectin",
    )


class Item(Base):
    """Master data table matching Dummy_Items_Data.xlsx (sheet: Items)."""

    __tablename__ = "items"

    item_id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False, index=True
    )
    item_description: Mapped[str] = mapped_column(String(500), nullable=False)
    product_lifecycle_state_id: Mapped[str] = mapped_column(String(64), nullable=False)
    default_warehouse_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    essential_product_flag: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    item_category_description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    item_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stock_qty: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), default=Decimal("50.00"), nullable=False
    )
    is_rx: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_false(), nullable=False
    )
    is_obsolete: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_false(), nullable=False
    )
    is_supplemental: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_false(), nullable=False
    )
    supplemental_item_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_superseded: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=sa_false(), nullable=False
    )
    superseded_items: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=True
    )

    @property
    def status(self) -> str:
        """Alias lifecycle state as status for rule checks."""
        return self.product_lifecycle_state_id


class SalesOrderHeader(Base):
    """Sales order header created from validated invoice orders."""

    __tablename__ = "sales_order_headers"

    so_number: Mapped[str] = mapped_column(String(32), primary_key=True, index=True)
    customer_no: Mapped[int] = mapped_column(
        Integer, ForeignKey("customers.customer_no", ondelete="RESTRICT"), nullable=False
    )
    bill_to_customer_no: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("customers.customer_no", ondelete="RESTRICT"), nullable=True
    )
    ship_to_customer_no: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("customers.customer_no", ondelete="RESTRICT"), nullable=True
    )
    invoice_number: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    po_number: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    email_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    source_attachment: Mapped[str | None] = mapped_column(String(255), nullable=True)
    order_date: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, server_default=func.now(), nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), default="PENDING", nullable=False)
    has_rx_items: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    exception_flags: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default="[]", nullable=False
    )
    flagged_items_map: Mapped[dict[str, list[str]]] = mapped_column(
        JSON, default=dict, server_default="{}", nullable=False
    )
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    comments: Mapped[str | None] = mapped_column(Text, nullable=True)

    customer: Mapped["Customer"] = relationship(
        back_populates="sales_orders",
        foreign_keys=[customer_no],
    )
    lines: Mapped[list["SalesOrderLine"]] = relationship(
        back_populates="header", cascade="all, delete-orphan", lazy="selectin"
    )
    shipments: Mapped[list["Shipment"]] = relationship(
        back_populates="header", cascade="all, delete-orphan", lazy="selectin"
    )


class SalesOrderLine(Base):
    """Individual item line belonging to a sales order."""

    __tablename__ = "sales_order_lines"

    line_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    so_number: Mapped[str] = mapped_column(
        String(32), ForeignKey("sales_order_headers.so_number", ondelete="CASCADE"), nullable=False
    )
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    item_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("items.item_id", ondelete="RESTRICT"), nullable=False
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    line_total: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    fulfillment_type: Mapped[str] = mapped_column(String(32), nullable=False)

    header: Mapped["SalesOrderHeader"] = relationship(back_populates="lines")
    item: Mapped["Item"] = relationship()

    @property
    def item_description(self) -> str | None:
        """Return item_description safely when the item relationship is loaded."""
        loaded_item = sa_inspect(self).dict.get("item")
        return loaded_item.item_description if loaded_item is not None else None


class Shipment(Base):
    """Warehouse reservation and shipment dispatch record."""

    __tablename__ = "shipments"

    shipment_id: Mapped[str] = mapped_column(String(32), primary_key=True, index=True)
    so_number: Mapped[str] = mapped_column(
        String(32), ForeignKey("sales_order_headers.so_number", ondelete="CASCADE"), nullable=False
    )
    warehouse_code: Mapped[str] = mapped_column(String(32), nullable=False)
    shipping_address: Mapped[str] = mapped_column(Text, nullable=False)
    shipment_status: Mapped[str] = mapped_column(String(32), default="RESERVED", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, server_default=func.now(), nullable=False
    )

    header: Mapped["SalesOrderHeader"] = relationship(back_populates="shipments")


class BusinessOrderLog(Base):
    """SharePoint-style business audit tracker for all incoming email orders."""

    __tablename__ = "business_order_logs"

    log_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    email_category: Mapped[str] = mapped_column(
        String(32), default="PROCESS", server_default="PROCESS", nullable=False, index=True
    )
    invoice_number: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    po_number: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    source_attachment: Mapped[str | None] = mapped_column(String(255), nullable=True)
    same_po_as_attachments: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default="[]", nullable=False
    )
    so_number: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    customer_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bill_to_customer_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ship_to_customer_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    match_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    contains_rx: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    exception_flags: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default="[]", nullable=False
    )
    flagged_items_map: Mapped[dict[str, list[str]]] = mapped_column(
        JSON, default=dict, server_default="{}", nullable=False
    )
    processing_status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    comments: Mapped[str | None] = mapped_column(Text, nullable=True)
    pending_order_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    raw_email_event: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, server_default=func.now(), nullable=False
    )


class ConnectedMailbox(Base):
    """OAuth 2.0 delegated Outlook/Microsoft 365 mailboxes connected via dashboard."""

    __tablename__ = "connected_mailboxes"

    mailbox_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email_address: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    access_token: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow_aware, server_default=func.now(), nullable=False
    )

    processed_emails: Mapped[list["ProcessedEmail"]] = relationship(
        back_populates="mailbox", cascade="all, delete-orphan"
    )


class ProcessedEmail(Base):
    """Idempotency / deduplication guard for polled Graph API messages."""

    __tablename__ = "processed_emails"

    internet_message_id: Mapped[str] = mapped_column(String(512), primary_key=True)
    mailbox_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("connected_mailboxes.mailbox_id", ondelete="CASCADE"), nullable=False, index=True
    )
    subject: Mapped[str | None] = mapped_column(String(500), nullable=True)
    sender: Mapped[str | None] = mapped_column(String(255), nullable=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow_aware, server_default=func.now(), nullable=False
    )

    mailbox: Mapped["ConnectedMailbox"] = relationship(back_populates="processed_emails")
