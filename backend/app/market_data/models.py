from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, TenantScopedMixin


class CandleRecord(TenantScopedMixin, Base):
    __tablename__ = "market_candles"
    __table_args__ = (
        UniqueConstraint("user_id", "instrument_id", "timeframe_minutes", "timestamp", name="uq_market_candle_key"),
        CheckConstraint("timeframe_minutes IN (1, 5, 15)", name="ck_market_candle_timeframe"),
        CheckConstraint("high >= low AND high >= open AND high >= close", name="ck_market_candle_high"),
        CheckConstraint("low <= open AND low <= close", name="ck_market_candle_low"),
        CheckConstraint("volume >= 0", name="ck_market_candle_volume"),
        Index("ix_market_candles_instrument_time", "instrument_id", "timestamp"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    instrument_id: Mapped[str] = mapped_column(String(100), nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    timeframe_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    open: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    high: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    low: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    close: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    volume: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
