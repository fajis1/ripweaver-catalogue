"""Add isolated Family Plan quarantine and published lookup tables.

Revision ID: 0005
Revises: 0004
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "family_plan_quarantine",
        sa.Column("submission_id", sa.String(length=36), nullable=False),
        sa.Column("installation_id", sa.String(length=36), nullable=False),
        sa.Column("disc_fingerprint", sa.String(length=16), nullable=False),
        sa.Column("content_hash", sa.String(length=32), nullable=True),
        sa.Column("title_index", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("idempotency_key_sha256", sa.String(length=64), nullable=False),
        sa.Column("client_version", sa.String(length=64), nullable=False),
        sa.Column("validation_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("rejection_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'rejected')",
            name="ck_family_plan_quarantine_status",
        ),
        sa.ForeignKeyConstraint(["installation_id"], ["installations.installation_id"]),
        sa.PrimaryKeyConstraint("submission_id"),
        sa.UniqueConstraint(
            "installation_id",
            "idempotency_key_sha256",
            name="uq_family_plan_quarantine_installation_idempotency",
        ),
    )
    op.create_index(
        op.f("ix_family_plan_quarantine_content_hash"),
        "family_plan_quarantine",
        ["content_hash"],
        unique=False,
    )
    op.create_index(
        op.f("ix_family_plan_quarantine_disc_fingerprint"),
        "family_plan_quarantine",
        ["disc_fingerprint"],
        unique=False,
    )
    op.create_index(
        op.f("ix_family_plan_quarantine_installation_id"),
        "family_plan_quarantine",
        ["installation_id"],
        unique=False,
    )

    op.create_table(
        "family_plans",
        sa.Column("plan_id", sa.String(length=36), nullable=False),
        sa.Column("disc_fingerprint", sa.String(length=16), nullable=False),
        sa.Column("content_hash", sa.String(length=32), nullable=True),
        sa.Column("title_index", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("independent_support", sa.Integer(), nullable=False),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("source_submission_id", sa.String(length=36), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('confirmed', 'provisional')",
            name="ck_family_plans_state",
        ),
        sa.PrimaryKeyConstraint("plan_id"),
        sa.UniqueConstraint(
            "disc_fingerprint",
            "payload_sha256",
            name="uq_family_plans_fingerprint_payload",
        ),
    )
    op.create_index(
        op.f("ix_family_plans_content_hash"),
        "family_plans",
        ["content_hash"],
        unique=False,
    )
    op.create_index(
        op.f("ix_family_plans_disc_fingerprint"),
        "family_plans",
        ["disc_fingerprint"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_family_plans_disc_fingerprint"),
        table_name="family_plans",
    )
    op.drop_index(
        op.f("ix_family_plans_content_hash"),
        table_name="family_plans",
    )
    op.drop_table("family_plans")

    op.drop_index(
        op.f("ix_family_plan_quarantine_installation_id"),
        table_name="family_plan_quarantine",
    )
    op.drop_index(
        op.f("ix_family_plan_quarantine_disc_fingerprint"),
        table_name="family_plan_quarantine",
    )
    op.drop_index(
        op.f("ix_family_plan_quarantine_content_hash"),
        table_name="family_plan_quarantine",
    )
    op.drop_table("family_plan_quarantine")
