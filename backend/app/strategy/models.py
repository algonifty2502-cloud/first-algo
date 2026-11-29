from datetime import datetime
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKeyConstraint, Index, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, TenantScopedMixin


class DetectedPatternRecord(TenantScopedMixin, Base):
    __tablename__ = "detected_patterns"
    __table_args__ = (
        UniqueConstraint("user_id", "event_id", name="uq_detected_pattern_event_id"),
        CheckConstraint("timeframe_minutes IN (1, 5, 15)", name="ck_detected_pattern_timeframe"),
        Index("ix_detected_patterns_instrument_confirmed", "instrument_id", "confirmed_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    instrument_id: Mapped[str] = mapped_column(String(100), nullable=False)
    timeframe_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    left_bars: Mapped[int] = mapped_column(Integer, nullable=False)
    right_bars: Mapped[int] = mapped_column(Integer, nullable=False)
    previous_swing_high_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    previous_swing_high_price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    lower_low_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lower_low_price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    lower_high_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lower_high_price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False, default="LL_LH_STRUCTURE")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class TradingSignalRecord(TenantScopedMixin, Base):
    __tablename__ = "trading_signals"
    __table_args__ = (
        UniqueConstraint("user_id", "event_id", name="uq_trading_signal_event_id"),
        ForeignKeyConstraint(["user_id", "event_id"], ["detected_patterns.user_id", "detected_patterns.event_id"], ondelete="CASCADE"),
        CheckConstraint("executable = false", name="ck_strategy_signal_execution_disabled"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), nullable=False)
    signal_type: Mapped[str] = mapped_column(String(32), nullable=False)
    execution_side: Mapped[str | None] = mapped_column(String(8), nullable=True)
    executable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    mapping_state: Mapped[str] = mapped_column(String(48), nullable=False, default="disabled_pending_confirmation")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class StrategySetupRecord(TenantScopedMixin, Base):
    """
    Persisted state machine record for Exact 3-Candle Breakout Strategy
    with Second-Candle High Invalidation.
    """
    __tablename__ = "strategy_setups"
    __table_args__ = (
        UniqueConstraint("user_id", "setup_id", name="uq_strategy_setup_id"),
        Index("ix_strategy_setups_instrument_state", "instrument_id", "state"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    setup_id: Mapped[str] = mapped_column(String(64), nullable=False)
    instrument_id: Mapped[str] = mapped_column(String(100), nullable=False)
    timeframe_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    state: Mapped[str] = mapped_column(String(64), nullable=False, default="IDLE")
    status_message: Mapped[str] = mapped_column(String(255), nullable=False, default="Waiting for first red candle")

    # Candle 1: First Red Candle
    c1_open: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    c1_high: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    c1_low: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    c1_close: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    c1_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    c1_volume: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Candle 2: Break C1 Low, Close Green, Never Break C1 High
    c2_open: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    c2_high: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    c2_low: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    c2_close: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    c2_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    c2_volume: Mapped[int | None] = mapped_column(Integer, nullable=True)
    c2_low_broken: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    c2_high_breached: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Candle 3 / Strategy Levels
    entry_trigger_level: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)  # C2_HIGH
    stop_loss_level: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)      # C2_LOW
    c2_range: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)             # C2_HIGH - C2_LOW
    target_points: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)        # (C2_HIGH - C2_LOW) * 80%
    target_level: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)         # C2_HIGH + target_points
    c3_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    c3_breakout_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Options & Execution Mapping
    selected_contract_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    option_entry_avg_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    option_live_premium: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    option_exit_avg_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exit_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    invalidation_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
