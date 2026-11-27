"""Add persistent risk limits and emergency-stop state."""
from alembic import op
import sqlalchemy as sa

revision = "0004_risk_settings"
down_revision = "0003_simulated_options"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "risk_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("capital_allocation_pct", sa.Numeric(5, 2), nullable=True),
        sa.Column("daily_max_loss", sa.Numeric(14, 2), nullable=True),
        sa.Column("square_off_time", sa.Time(), server_default=sa.text("'15:15:00'"), nullable=False),
        sa.Column("emergency_stop", sa.Boolean(), nullable=False),
        sa.Column("stop_loss_pct", sa.Numeric(5, 2), nullable=False),
        sa.Column("profit_target_pct", sa.Numeric(5, 2), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("id = 1", name="ck_risk_settings_singleton"),
        sa.CheckConstraint(
            "capital_allocation_pct IS NULL OR (capital_allocation_pct > 0 AND capital_allocation_pct <= 100)",
            name="ck_risk_allocation_range",
        ),
        sa.CheckConstraint("daily_max_loss IS NULL OR daily_max_loss > 0", name="ck_risk_daily_loss_positive"),
        sa.CheckConstraint("stop_loss_pct = 10", name="ck_risk_stop_loss_fixed"),
        sa.CheckConstraint("profit_target_pct = 20", name="ck_risk_target_fixed"),
    )


def downgrade() -> None:
    op.drop_table("risk_settings")
