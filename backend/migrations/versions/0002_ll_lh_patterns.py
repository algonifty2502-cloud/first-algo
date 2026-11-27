"""Store confirmed LL-LH structures and disabled strategy events."""
from alembic import op
import sqlalchemy as sa

revision = "0002_ll_lh_patterns"
down_revision = "0001_market_candles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "detected_patterns",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.String(length=64), nullable=False),
        sa.Column("instrument_id", sa.String(length=100), nullable=False),
        sa.Column("timeframe_minutes", sa.Integer(), nullable=False),
        sa.Column("left_bars", sa.Integer(), nullable=False),
        sa.Column("right_bars", sa.Integer(), nullable=False),
        sa.Column("previous_swing_high_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("previous_swing_high_price", sa.Numeric(14, 4), nullable=False),
        sa.Column("lower_low_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lower_low_price", sa.Numeric(14, 4), nullable=False),
        sa.Column("lower_high_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lower_high_price", sa.Numeric(14, 4), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("timeframe_minutes IN (1, 5, 15)", name="ck_detected_pattern_timeframe"),
        sa.UniqueConstraint("event_id", name="uq_detected_pattern_event_id"),
    )
    op.create_index(
        "ix_detected_patterns_instrument_confirmed",
        "detected_patterns",
        ["instrument_id", "confirmed_at"],
    )
    op.create_table(
        "trading_signals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "event_id",
            sa.String(length=64),
            sa.ForeignKey("detected_patterns.event_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("signal_type", sa.String(length=32), nullable=False),
        sa.Column("execution_side", sa.String(length=8), nullable=True),
        sa.Column("executable", sa.Boolean(), nullable=False),
        sa.Column("mapping_state", sa.String(length=48), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("executable = false", name="ck_strategy_signal_execution_disabled"),
        sa.UniqueConstraint("event_id", name="uq_trading_signal_event_id"),
    )


def downgrade() -> None:
    op.drop_table("trading_signals")
    op.drop_index("ix_detected_patterns_instrument_confirmed", table_name="detected_patterns")
    op.drop_table("detected_patterns")
