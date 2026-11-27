"""Add system audit log storage."""
from alembic import op
import sqlalchemy as sa

revision = "0007_system_audit_logs"
down_revision = "0006_portfolio_account"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "audit_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("category", sa.String(length=40), nullable=False),
        sa.Column("severity", sa.String(length=12), nullable=False, server_default="INFO"),
        sa.Column("event", sa.String(length=80), nullable=False),
        sa.Column("message", sa.String(length=300), nullable=False),
        sa.Column("instrument_identifier", sa.String(length=120), nullable=True),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("severity IN ('INFO', 'WARNING', 'ERROR')", name="ck_system_log_severity"),
    )
    op.create_index("ix_audit_events_created", "audit_events", ["created_at"])
    op.create_index("ix_audit_events_category_created", "audit_events", ["category", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_audit_events_category_created", table_name="audit_events")
    op.drop_index("ix_audit_events_created", table_name="audit_events")
    op.drop_table("audit_events")
