"""Add supplemental_item_id, is_superseded, superseded_items, and log review/retry payloads.

Revision ID: 0004_superseded_supp_review
Revises: 0003_multi_po_flags
Create Date: 2026-12-19
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0004_superseded_supp_review"
down_revision: Union[str, None] = "0003_multi_po_flags"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("items", sa.Column("supplemental_item_id", sa.Integer(), nullable=True))
    op.add_column(
        "items",
        sa.Column("is_superseded", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("items", sa.Column("superseded_items", sa.Integer(), nullable=True))

    op.add_column(
        "business_order_logs",
        sa.Column("pending_order_payload", sa.JSON(), nullable=True),
    )
    op.add_column(
        "business_order_logs",
        sa.Column("raw_email_event", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("business_order_logs", "raw_email_event")
    op.drop_column("business_order_logs", "pending_order_payload")
    op.drop_column("items", "superseded_items")
    op.drop_column("items", "is_superseded")
    op.drop_column("items", "supplemental_item_id")
