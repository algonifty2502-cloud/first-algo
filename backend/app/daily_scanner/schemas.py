"""
Pydantic schemas for Daily Chart Pattern Scanner.
"""
from datetime import datetime, date
from decimal import Decimal
from typing import Optional, List
from pydantic import BaseModel, Field, ConfigDict


class InstrumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    symbol: str
    trading_symbol: str
    company_name: str
    instrument_token: str
    exchange: str
    segment_category: str  # NSE_EQ, NSE_FNO, BOTH
    lot_size: int
    is_fno_eligible: bool
    is_active: bool
    last_synced_at: datetime


class CandleDailyInput(BaseModel):
    symbol: str
    candle_date: date
    open: Decimal = Field(gt=0)
    high: Decimal = Field(gt=0)
    low: Decimal = Field(gt=0)
    close: Decimal = Field(gt=0)
    volume: int = Field(default=0, ge=0)


class DailyScannerSignalResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    signal_id: str
    symbol: str
    trading_symbol: str
    company_name: str
    instrument_token: str
    segment_category: str
    strategy_version: str
    signal_timestamp: datetime
    d1_date: date
    d2_date: date
    d3_date: date
    d1_high: Decimal
    d1_low: Decimal
    d2_high: Decimal
    d2_low: Decimal
    entry_trigger_price: Decimal
    stop_loss_reference: Decimal
    current_price: Optional[Decimal] = None
    distance_from_trigger_pct: Optional[Decimal] = None
    status: str
    status_reason: str
    data_source: str
    last_verified_at: datetime


class DailyScannerSummaryResponse(BaseModel):
    total_eligible_stocks: int
    total_equity_stocks: int
    total_fno_stocks: int
    scanned_stocks: int
    pending_stocks: int
    failed_stocks: int
    valid_setups_count: int
    buy_signals_count: int
    active_signals_count: int
    sl_triggered_count: int
    expired_setups_count: int
    last_completed_scan_time: Optional[datetime]
    live_feed_connected: bool
    strategy_version: str = "DAILY_THREE_CANDLE_BREAKOUT_V1"
    execution_capability: str = "SIGNAL_GENERATION_ONLY (NO TRADING / NO ORDERS)"
    scan_status: Optional[str] = None
    scan_error: Optional[str] = None


class ScanJobStatusResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job_id: str
    scan_date: date
    status: str
    total_eligible_stocks: int
    total_equity_stocks: int
    total_fno_stocks: int
    scanned_stocks: int
    pending_stocks: int
    failed_stocks: int
    setups_found: int
    signals_generated: int
    started_at: datetime
    completed_at: Optional[datetime] = None
    error_summary: Optional[str] = None


class LiveTickProcessInput(BaseModel):
    token: str
    price: Decimal = Field(gt=0)
    timestamp: Optional[datetime] = None
    high: Optional[Decimal] = None
    low: Optional[Decimal] = None
