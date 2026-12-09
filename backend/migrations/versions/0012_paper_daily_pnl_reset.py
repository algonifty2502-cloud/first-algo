"""Add paper_daily_pnl_reset table: per-user PAPER "Reset Daily P&L" baseline for the day."""
from alembic import op
import sqlalchemy as sa

revision = "0012_paper_daily_pnl_reset"
down_revision = "0011_algo_run_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "paper_daily_pnl_reset" in set(sa.inspect(bind).get_table_names()):
        return
    op.create_table(
        "paper_daily_pnl_reset",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=True, index=True),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("baseline", sa.Numeric(16, 4), nullable=False),
        sa.Column("reset_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", name="uq_paper_daily_pnl_reset_user"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if "paper_daily_pnl_reset" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("paper_daily_pnl_reset")
