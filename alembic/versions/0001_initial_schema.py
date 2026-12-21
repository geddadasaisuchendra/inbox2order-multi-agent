"""Initial schema for order and warehouse automation.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-16
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0001_initial_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(sa.schema.CreateSequence(sa.Sequence("so_number_seq", start=10001, increment=1)))
    op.execute(sa.schema.CreateSequence(sa.Sequence("shipment_id_seq", start=10001, increment=1)))

    op.create_table(
        "customers",
        sa.Column("customer_no", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("customer_name", sa.String(length=255), nullable=False),
        sa.Column("street_address", sa.String(length=255), nullable=True),
        sa.Column("city", sa.String(length=120), nullable=True),
        sa.Column("state", sa.String(length=60), nullable=True),
        sa.Column("zip_code", sa.String(length=32), nullable=True),
        sa.Column("country", sa.String(length=64), nullable=True),
        sa.Column("customer_phone", sa.String(length=32), nullable=True),
        sa.Column("customer_email", sa.String(length=255), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("customer_no"),
    )
    op.create_index("ix_customers_customer_no", "customers", ["customer_no"])

    op.create_table(
        "items",
        sa.Column("item_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("item_description", sa.String(length=500), nullable=False),
        sa.Column("product_lifecycle_state_id", sa.String(length=64), nullable=False),
        sa.Column("default_warehouse_code", sa.String(length=32), nullable=True),
        sa.Column("essential_product_flag", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("item_category_description", sa.String(length=255), nullable=True),
        sa.Column("item_category", sa.String(length=64), nullable=True),
        sa.Column("stock_qty", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("unit_price", sa.Numeric(10, 2), nullable=False, server_default="50.00"),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("item_id"),
    )
    op.create_index("ix_items_item_id", "items", ["item_id"])

    op.create_table(
        "sales_order_headers",
        sa.Column("so_number", sa.String(length=32), nullable=False),
        sa.Column("customer_no", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("invoice_number", sa.String(length=64), nullable=False),
        sa.Column("order_date", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("has_rx_items", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("total_amount", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
        sa.Column("comments", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["customer_no"], ["customers.customer_no"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("so_number"),
        sa.UniqueConstraint("invoice_number"),
    )
    op.create_index("ix_sales_order_headers_so_number", "sales_order_headers", ["so_number"])
    op.create_index("ix_sales_order_headers_invoice_number", "sales_order_headers", ["invoice_number"])

    op.create_table(
        "sales_order_lines",
        sa.Column("line_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("so_number", sa.String(length=32), nullable=False),
        sa.Column("line_number", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("unit_price", sa.Numeric(10, 2), nullable=False),
        sa.Column("line_total", sa.Numeric(12, 2), nullable=False),
        sa.Column("fulfillment_type", sa.String(length=32), nullable=False),
        sa.ForeignKeyConstraint(["item_id"], ["items.item_id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["so_number"], ["sales_order_headers.so_number"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("line_id"),
    )

    op.create_table(
        "shipments",
        sa.Column("shipment_id", sa.String(length=32), nullable=False),
        sa.Column("so_number", sa.String(length=32), nullable=False),
        sa.Column("warehouse_code", sa.String(length=32), nullable=False),
        sa.Column("shipping_address", sa.Text(), nullable=False),
        sa.Column("shipment_status", sa.String(length=32), nullable=False, server_default="RESERVED"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["so_number"], ["sales_order_headers.so_number"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("shipment_id"),
    )
    op.create_index("ix_shipments_shipment_id", "shipments", ["shipment_id"])

    op.create_table(
        "business_order_logs",
        sa.Column("log_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("email_id", sa.String(length=128), nullable=False),
        sa.Column("invoice_number", sa.String(length=64), nullable=True),
        sa.Column("so_number", sa.String(length=32), nullable=True),
        sa.Column("customer_no", sa.Integer(), nullable=True),
        sa.Column("contains_rx", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("processing_status", sa.String(length=32), nullable=False),
        sa.Column("comments", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("log_id"),
    )
    op.create_index("ix_business_order_logs_email_id", "business_order_logs", ["email_id"])
    op.create_index("ix_business_order_logs_invoice_number", "business_order_logs", ["invoice_number"])
    op.create_index("ix_business_order_logs_so_number", "business_order_logs", ["so_number"])
    op.create_index("ix_business_order_logs_processing_status", "business_order_logs", ["processing_status"])


def downgrade() -> None:
    op.drop_table("business_order_logs")
    op.drop_table("shipments")
    op.drop_table("sales_order_lines")
    op.drop_table("sales_order_headers")
    op.drop_table("items")
    op.drop_table("customers")
    op.execute(sa.schema.DropSequence(sa.Sequence("shipment_id_seq")))
    op.execute(sa.schema.DropSequence(sa.Sequence("so_number_seq")))
