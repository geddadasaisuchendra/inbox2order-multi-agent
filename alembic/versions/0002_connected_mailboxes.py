"""Add connected_mailboxes and processed_emails tables for Outlook OAuth connector.

Revision ID: 0002_connected_mailboxes
Revises: 0001_initial_schema
Create Date: 2026-12-16
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002_connected_mailboxes"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "connected_mailboxes",
        sa.Column("mailbox_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("email_address", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=255), nullable=True),
        sa.Column("access_token", sa.Text(), nullable=False),
        sa.Column("refresh_token", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_polled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("mailbox_id"),
        sa.UniqueConstraint("email_address"),
    )
    op.create_index(
        "ix_connected_mailboxes_email_address",
        "connected_mailboxes",
        ["email_address"],
    )

    op.create_table(
        "processed_emails",
        sa.Column("internet_message_id", sa.String(length=512), nullable=False),
        sa.Column("mailbox_id", sa.Integer(), nullable=False),
        sa.Column("subject", sa.String(length=500), nullable=True),
        sa.Column("sender", sa.String(length=255), nullable=True),
        sa.Column(
            "processed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["mailbox_id"],
            ["connected_mailboxes.mailbox_id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("internet_message_id"),
    )
    op.create_index(
        "ix_processed_emails_mailbox_id",
        "processed_emails",
        ["mailbox_id"],
    )


def downgrade() -> None:
    op.drop_table("processed_emails")
    op.drop_table("connected_mailboxes")
