"""Add mobile audit checks table.

Revision ID: mobile_audit_checks
Revises: geo_audit_reports
Create Date: 2026-12-28 05:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "mobile_audit_checks"
down_revision: Union[str, Sequence[str], None] = "geo_audit_reports"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "mobile_audit_checks",
        sa.Column("audit_id", sa.String(length=64), nullable=False),
        sa.Column("start_url", sa.String(length=2048), nullable=False),
        sa.Column(
            "status",
            postgresql.ENUM(
                "PENDING",
                "RUNNING",
                "COMPLETED",
                "FAILED",
                "CANCELLED",
                name="mobile_audit_status",
                create_type=True,
            ),
            nullable=False,
        ),
        sa.Column("total_pages", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("crawled_pages", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("pages_failed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("rules_passed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("rules_failed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("pass_percentage", sa.Float(), nullable=False, server_default=sa.text("0.0")),
        sa.Column("site_score", sa.Float(), nullable=False, server_default=sa.text("0.0")),
        sa.Column("coverage", sa.Float(), nullable=False, server_default=sa.text("0.0")),
        sa.Column(
            "started_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("report_json", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("audit_id", name=op.f("mobile_audit_checks_pkey")),
    )
    op.create_index(
        op.f("ix_mobile_audit_checks_start_url"),
        "mobile_audit_checks",
        ["start_url"],
        unique=False,
    )
    op.create_index(
        op.f("ix_mobile_audit_checks_audit_id"),
        "mobile_audit_checks",
        ["audit_id"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_mobile_audit_checks_audit_id"), table_name="mobile_audit_checks")
    op.drop_index(op.f("ix_mobile_audit_checks_start_url"), table_name="mobile_audit_checks")
    op.drop_table("mobile_audit_checks")
    op.execute("DROP TYPE IF EXISTS mobile_audit_status")
