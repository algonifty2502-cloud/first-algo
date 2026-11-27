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
