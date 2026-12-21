"""Add multi-PO, fuzzy customer match, and exception flag columns.

Revision ID: 0003_multi_po_flags_and_fuzzy_matching
Revises: 0002_connected_mailboxes
Create Date: 2026-12-17
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0003_multi_po_flags"
down_revision: Union[str, None] = "0002_connected_mailboxes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "items",
        sa.Column("is_rx", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "items",
        sa.Column("is_obsolete", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "items",
        sa.Column("is_supplemental", sa.Boolean(), nullable=False, server_default=sa.false()),
    )

    op.add_column(
        "sales_order_headers",
        sa.Column("bill_to_customer_no", sa.Integer(), nullable=True),
    )
    op.add_column(
        "sales_order_headers",
        sa.Column("ship_to_customer_no", sa.Integer(), nullable=True),
    )
    op.add_column(
        "sales_order_headers",
        sa.Column("po_number", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "sales_order_headers",
        sa.Column("email_id", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "sales_order_headers",
        sa.Column("source_attachment", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "sales_order_headers",
        sa.Column("exception_flags", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "sales_order_headers",
        sa.Column("flagged_items_map", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.create_foreign_key(
        "fk_so_bill_to_customer",
        "sales_order_headers",
        "customers",
        ["bill_to_customer_no"],
        ["customer_no"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        "fk_so_ship_to_customer",
        "sales_order_headers",
        "customers",
        ["ship_to_customer_no"],
        ["customer_no"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_sales_order_headers_po_number", "sales_order_headers", ["po_number"])
    op.create_index("ix_sales_order_headers_email_id", "sales_order_headers", ["email_id"])

    op.add_column(
        "business_order_logs",
        sa.Column("email_category", sa.String(length=32), nullable=False, server_default="PROCESS"),
    )
    op.add_column(
        "business_order_logs",
        sa.Column("po_number", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "business_order_logs",
        sa.Column("source_attachment", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "business_order_logs",
        sa.Column("same_po_as_attachments", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "business_order_logs",
        sa.Column("bill_to_customer_no", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "business_order_logs",
        sa.Column("ship_to_customer_no", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "business_order_logs",
        sa.Column("match_confidence", sa.Float(), nullable=True),
    )
    op.add_column(
        "business_order_logs",
        sa.Column("exception_flags", sa.JSON(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "business_order_logs",
        sa.Column("flagged_items_map", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.create_index(
        "ix_business_order_logs_email_category",
        "business_order_logs",
        ["email_category"],
    )
    op.create_index(
        "ix_business_order_logs_po_number",
        "business_order_logs",
        ["po_number"],
    )


def downgrade() -> None:
    op.drop_index("ix_business_order_logs_po_number", table_name="business_order_logs")
    op.drop_index("ix_business_order_logs_email_category", table_name="business_order_logs")
    for col in (
        "flagged_items_map",
        "exception_flags",
        "match_confidence",
        "ship_to_customer_no",
        "bill_to_customer_no",
        "same_po_as_attachments",
        "source_attachment",
        "po_number",
        "email_category",
    ):
        op.drop_column("business_order_logs", col)

    op.drop_index("ix_sales_order_headers_email_id", table_name="sales_order_headers")
    op.drop_index("ix_sales_order_headers_po_number", table_name="sales_order_headers")
    op.drop_constraint("fk_so_ship_to_customer", "sales_order_headers", type_="foreignkey")
    op.drop_constraint("fk_so_bill_to_customer", "sales_order_headers", type_="foreignkey")
    for col in (
        "flagged_items_map",
        "exception_flags",
        "source_attachment",
        "email_id",
        "po_number",
        "ship_to_customer_no",
        "bill_to_customer_no",
    ):
        op.drop_column("sales_order_headers", col)

    op.drop_column("items", "is_supplemental")
    op.drop_column("items", "is_obsolete")
    op.drop_column("items", "is_rx")
