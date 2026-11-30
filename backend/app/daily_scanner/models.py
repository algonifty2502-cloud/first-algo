"""
Database models for Daily Chart Pattern Scanner.
Isolated from order execution tables.
"""
from datetime import datetime, date
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, TenantScopedMixin


class DailyScannerInstrument(TenantScopedMixin, Base):
    """
    Eligible NSE Equity and NSE F&O underlying stocks discovered from Angel One SmartAPI.
    """
    __tablename__ = "daily_scanner_instruments"
    __table_args__ = (
        UniqueConstraint("user_id", "symbol", name="uq_daily_scanner_symbol"),
        Index("ix_daily_scanner_inst_segment", "segment_category"),
        Index("ix_daily_scanner_inst_active", "is_active"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    trading_symbol: Mapped[str] = mapped_column(String(60), nullable=False)
    company_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    instrument_token: Mapped[str] = mapped_column(String(30), nullable=False)
    exchange: Mapped[str] = mapped_column(String(10), nullable=False, default="NSE")
    segment_category: Mapped[str] = mapped_column(String(20), nullable=False)  # NSE_EQ, NSE_FNO, BOTH
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    tick_size: Mapped[Decimal] = mapped_column(Numeric(10, 4), nullable=False, default=Decimal("0.05"))
    is_fno_eligible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class DailyScannerCandle(TenantScopedMixin, Base):
    """
    Exchange-aligned 1-Day (Daily) OHLC candles for scanned stocks.
    """
    __tablename__ = "daily_scanner_candles"
    __table_args__ = (
        UniqueConstraint("user_id", "symbol", "candle_date", name="uq_daily_candle_symbol_date"),
        Index("ix_daily_candles_sym_date", "symbol", "candle_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    instrument_token: Mapped[str] = mapped_column(String(30), nullable=False)
    candle_date: Mapped[date] = mapped_column(Date, nullable=False)
    open: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    high: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    low: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    close: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    volume: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_completed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class DailyScannerSetup(TenantScopedMixin, Base):
    """
    State machine for the 3-Candle Daily Breakout Strategy.
    """
    __tablename__ = "daily_scanner_setups"
    __table_args__ = (
        UniqueConstraint("user_id", "fingerprint", name="uq_daily_scanner_setup_fp"),
        Index("ix_daily_scanner_setup_sym_st", "symbol", "state"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(100), nullable=False)
    symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    instrument_token: Mapped[str] = mapped_column(String(30), nullable=False)
    strategy_version: Mapped[str] = mapped_column(String(40), nullable=False, default="DAILY_THREE_CANDLE_BREAKOUT_V1")
    state: Mapped[str] = mapped_column(String(50), nullable=False, default="IDLE")
    status_message: Mapped[str] = mapped_column(String(300), nullable=False, default="Setup initialized")

    # Day 1 Data
    d1_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    d1_open: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    d1_high: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    d1_low: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    d1_close: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    d1_volume: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Day 2 Data
    d2_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    d2_open: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    d2_high: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    d2_low: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    d2_close: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    d2_volume: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    d2_low_broken: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    d2_high_breached: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Day 3 Monitoring Levels
    entry_trigger_level: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)  # D2_HIGH
    stop_loss_level: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)      # D2_LOW
    d3_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    d3_breakout_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Market Verification
    data_source: Mapped[str] = mapped_column(String(30), nullable=False, default="ANGEL_ONE_SMARTAPI")
    last_verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class DailyScannerSignal(TenantScopedMixin, Base):
    """
    Stores generated BUY signals and signal status tracking.
    ABSOLUTELY NO EXECUTION CAPABILITY.
    """
    __tablename__ = "daily_scanner_signals"
    __table_args__ = (
        UniqueConstraint("user_id", "signal_id", name="uq_daily_scanner_signal_id"),
        Index("ix_daily_scanner_sig_status", "status"),
        Index("ix_daily_scanner_sig_sym", "symbol"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_id: Mapped[str] = mapped_column(String(64), nullable=False)
    symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    trading_symbol: Mapped[str] = mapped_column(String(60), nullable=False)
    company_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    instrument_token: Mapped[str] = mapped_column(String(30), nullable=False)
    segment_category: Mapped[str] = mapped_column(String(20), nullable=False)  # NSE_EQ, NSE_FNO, BOTH
    strategy_version: Mapped[str] = mapped_column(String(40), nullable=False, default="DAILY_THREE_CANDLE_BREAKOUT_V1")

    # Pattern Dates
    signal_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    d1_date: Mapped[date] = mapped_column(Date, nullable=False)
    d2_date: Mapped[date] = mapped_column(Date, nullable=False)
    d3_date: Mapped[date] = mapped_column(Date, nullable=False)

    # Reference Levels
    d1_high: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    d1_low: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    d2_high: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    d2_low: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    entry_trigger_price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)  # D2_HIGH
    stop_loss_reference: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)  # D2_LOW

    # Live Monitoring
    current_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    distance_from_trigger_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4), nullable=True)
    status: Mapped[str] = mapped_column(String(40), nullable=False, default="BUY_SIGNAL_GENERATED")
    # Allowed statuses:
    # BUY_SIGNAL_GENERATED, SIGNAL_ACTIVE, STOP_LOSS_TRIGGERED, SIGNAL_EXPIRED, SIGNAL_INVALIDATED, DATA_UNVERIFIED

    status_reason: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    data_source: Mapped[str] = mapped_column(String(30), nullable=False, default="ANGEL_ONE_SMARTAPI")
    last_verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class DailyScannerScanJob(TenantScopedMixin, Base):
    """
    Tracks daily scanning batch execution, coverage, and errors.
    """
    __tablename__ = "daily_scanner_scan_jobs"
    __table_args__ = (
        Index("ix_daily_scan_job_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    scan_date: Mapped[date] = mapped_column(Date, nullable=False)
    total_eligible_stocks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_equity_stocks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_fno_stocks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    scanned_stocks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pending_stocks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_stocks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    setups_found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    signals_generated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="PENDING")  # PENDING, RUNNING, COMPLETED, FAILED
    error_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class DailyScannerAuditLog(TenantScopedMixin, Base):
    """
    Audit trail for state transitions, scan jobs, and universe synchronizations.
    """
    __tablename__ = "daily_scanner_audit_logs"
    __table_args__ = (
        Index("ix_daily_scanner_audit_action", "action"),
        Index("ix_daily_scanner_audit_sym", "symbol"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    action: Mapped[str] = mapped_column(String(60), nullable=False)
    symbol: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    details: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
