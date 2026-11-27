"""Create market candle storage."""
from alembic import op
import sqlalchemy as sa

revision = "0001_market_candles"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "market_candles",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("instrument_id", sa.String(length=100), nullable=False),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("timeframe_minutes", sa.Integer(), nullable=False),
        sa.Column("open", sa.Numeric(14, 4), nullable=False),
        sa.Column("high", sa.Numeric(14, 4), nullable=False),
        sa.Column("low", sa.Numeric(14, 4), nullable=False),
        sa.Column("close", sa.Numeric(14, 4), nullable=False),
        sa.Column("volume", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.CheckConstraint("timeframe_minutes IN (1, 5, 15)", name="ck_market_candle_timeframe"),
        sa.CheckConstraint("high >= low AND high >= open AND high >= close", name="ck_market_candle_high"),
        sa.CheckConstraint("low <= open AND low <= close", name="ck_market_candle_low"),
        sa.CheckConstraint("volume >= 0", name="ck_market_candle_volume"),
        sa.UniqueConstraint(
            "instrument_id", "timeframe_minutes", "timestamp", name="uq_market_candle_key"
        ),
    )
    op.create_index(
        "ix_market_candles_instrument_time", "market_candles", ["instrument_id", "timestamp"]
    )


def downgrade() -> None:
    op.drop_index("ix_market_candles_instrument_time", table_name="market_candles")
    op.drop_table("market_candles")
