"""Add portfolio capital/cost settings and paper fill cost estimates."""
from alembic import op
import sqlalchemy as sa

revision = "0006_portfolio_account"
down_revision = "0005_paper_execution"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "portfolio_account",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("total_capital", sa.Numeric(16, 2), nullable=True),
        sa.Column("brokerage_per_order", sa.Numeric(12, 4), nullable=True),
        sa.Column("transaction_cost_pct", sa.Numeric(6, 4), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_portfolio_account_singleton"),
        sa.CheckConstraint("total_capital IS NULL OR total_capital > 0", name="ck_portfolio_total_capital_positive"),
        sa.CheckConstraint("brokerage_per_order IS NULL OR brokerage_per_order >= 0", name="ck_portfolio_brokerage_nonnegative"),
        sa.CheckConstraint("transaction_cost_pct IS NULL OR transaction_cost_pct >= 0", name="ck_portfolio_cost_rate_nonnegative"),
    )
    op.add_column(
        "paper_fills",
        sa.Column("estimated_cost", sa.Numeric(14, 4), server_default="0", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("paper_fills", "estimated_cost")
    op.drop_table("portfolio_account")
