"""Create persisted GEO audit reports.

Revision ID: geo_audit_reports
Revises: add_http_version_to_network
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "geo_audit_reports"
down_revision: Union[str, Sequence[str], None] = "add_http_version_to_network"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "geo_audit_checks",
        sa.Column("audit_id", sa.String(length=64), nullable=False),
        sa.Column("start_url", sa.String(length=2048), nullable=False),
        sa.Column(
            "status",
            sa.Enum("PENDING", "RUNNING", "COMPLETED", "FAILED", name="geo_audit_status"),
            nullable=False,
        ),
        sa.Column("total_pages", sa.Integer(), nullable=False),
        sa.Column("pages_done", sa.Integer(), nullable=False),
        sa.Column("pages_failed", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("report_json", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("audit_id", name=op.f("geo_audit_checks_pkey")),
    )
    op.create_index(
        op.f("ix_geo_audit_checks_audit_id"),
        "geo_audit_checks",
        ["audit_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_geo_audit_checks_start_url"),
        "geo_audit_checks",
        ["start_url"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_geo_audit_checks_start_url"), table_name="geo_audit_checks")
    op.drop_index(op.f("ix_geo_audit_checks_audit_id"), table_name="geo_audit_checks")
    op.drop_table("geo_audit_checks")
    op.execute("DROP TYPE IF EXISTS geo_audit_status")
