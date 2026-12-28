"""Add isolated pending-only trouble-ticket attachment quarantine.

Revision ID: 0006
Revises: 0005
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "attachment_quarantine",
        sa.Column("attachment_id", sa.String(length=36), nullable=False),
        sa.Column("installation_id", sa.String(length=36), nullable=False),
        sa.Column("ticket_id", sa.String(length=64), nullable=True),
        sa.Column("stored_filename", sa.String(length=64), nullable=False),
        sa.Column("sanitized_filename", sa.String(length=255), nullable=False),
        sa.Column("file_sha256", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("detected_mime_type", sa.String(length=100), nullable=False),
        sa.Column("scan_status", sa.String(length=32), nullable=False),
        sa.Column("scanner_version", sa.String(length=128), nullable=True),
        sa.Column("idempotency_key_sha256", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("rejection_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'rejected')",
            name="ck_attachment_quarantine_status",
        ),
        sa.ForeignKeyConstraint(["installation_id"], ["installations.installation_id"]),
        sa.PrimaryKeyConstraint("attachment_id"),
        sa.UniqueConstraint(
            "installation_id",
            "idempotency_key_sha256",
            name="uq_attachment_installation_idempotency",
        ),
    )
    op.create_index(
        op.f("ix_attachment_quarantine_installation_id"),
        "attachment_quarantine",
        ["installation_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_attachment_quarantine_ticket_id"),
        "attachment_quarantine",
        ["ticket_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_attachment_quarantine_created_at"),
        "attachment_quarantine",
        ["created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_attachment_quarantine_created_at"),
        table_name="attachment_quarantine",
    )
    op.drop_index(
        op.f("ix_attachment_quarantine_ticket_id"),
        table_name="attachment_quarantine",
    )
    op.drop_index(
        op.f("ix_attachment_quarantine_installation_id"),
        table_name="attachment_quarantine",
    )
    op.drop_table("attachment_quarantine")
