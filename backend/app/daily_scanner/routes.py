"""
FastAPI Routes for Daily Chart Pattern Scanner.
Strictly SIGNAL GENERATION ONLY.
Zero execution capabilities.
"""
from datetime import date
from typing import Annotated, Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session
from sqlalchemy import desc

from app.db import get_db
from app.daily_scanner.models import (
    DailyScannerInstrument,
    DailyScannerSignal,
    DailyScannerScanJob,
)
from app.daily_scanner.schemas import (
    DailyScannerSignalResponse,
    DailyScannerSummaryResponse,
    InstrumentResponse,
    ScanJobStatusResponse,
    CandleDailyInput,
    LiveTickProcessInput,
)
from app.daily_scanner.universe import UniverseDiscoveryEngine, UniverseSyncError
from app.daily_scanner.scanner_service import DailyScannerService, DailyScanUnavailable

router = APIRouter(prefix="/api/v1/daily-scanner", tags=["daily_scanner"])

# Module-level scanner service instance
scanner_service = DailyScannerService()


def scanner_db(db: Session = Depends(get_db)) -> Session:
    """DB session for scanner routes; removes legacy demo data once per user."""
    scanner_service.purge_legacy_demo_data(db)
    return db


@router.post("/sync-universe")
def sync_stock_universe(
    force_download: bool = Query(default=True),
    db: Session = Depends(scanner_db),
) -> Dict[str, Any]:
    """
    Synchronizes eligible NSE Equity and F&O underlying stocks
    using the official Angel One SmartAPI instrument master.
    """
    engine = UniverseDiscoveryEngine()
    try:
        return engine.sync_universe(db, force_download=force_download)
    except UniverseSyncError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get("/instruments", response_model=List[InstrumentResponse])
def list_instruments(
    segment: Optional[str] = Query(default=None, description="ALL, NSE_EQ, NSE_FNO, BOTH"),
    search: Optional[str] = Query(default=None, max_length=50),
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    db: Session = Depends(scanner_db),
) -> List[DailyScannerInstrument]:
    """Lists eligible scanned stock universe instruments."""
    query = db.query(DailyScannerInstrument).filter(DailyScannerInstrument.is_active == True)
    if segment and segment.upper() != "ALL":
        seg_upper = segment.upper()
        if seg_upper == "NSE_FNO":
            query = query.filter(DailyScannerInstrument.is_fno_eligible == True)
        elif seg_upper == "NSE_EQ":
            query = query.filter(DailyScannerInstrument.segment_category.in_(["NSE_EQ", "BOTH"]))
        else:
            query = query.filter(DailyScannerInstrument.segment_category == seg_upper)

    if search:
        search_term = f"%{search.strip().upper()}%"
        query = query.filter(
            (DailyScannerInstrument.symbol.ilike(search_term))
            | (DailyScannerInstrument.company_name.ilike(search_term))
        )

    return query.order_by(DailyScannerInstrument.symbol.asc()).offset(offset).limit(limit).all()


@router.post("/scan")
def trigger_daily_scan(
    target_date: Optional[date] = Query(default=None),
    limit: Optional[int] = Query(default=None, ge=1, le=2000),
    db: Session = Depends(scanner_db),
) -> Dict[str, Any]:
    """
    Starts the daily chart pattern scan across the universe using real
    Angel One daily candles. Runs in the background; poll /scan-status.
    SIGNAL GENERATION ONLY - ZERO ORDERS PLACED.
    """
    try:
        return scanner_service.start_daily_scan(db, target_date=target_date, symbols_limit=limit)
    except DailyScanUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except UniverseSyncError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get("/scan-status", response_model=Optional[ScanJobStatusResponse])
def get_scan_status(db: Session = Depends(scanner_db)) -> Optional[DailyScannerScanJob]:
    """Returns the latest daily scanning job status and statistics."""
    scanner_service.reconcile_stale_jobs(db)
    job = (
        db.query(DailyScannerScanJob)
        .order_by(desc(DailyScannerScanJob.started_at))
        .first()
    )
    return job


@router.get("/signals", response_model=List[DailyScannerSignalResponse])
def list_signals(
    status_filter: Optional[str] = Query(default=None, description="ALL, BUY_SIGNAL_GENERATED, SIGNAL_ACTIVE, STOP_LOSS_TRIGGERED, EXPIRED, INVALIDATED"),
    segment: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    db: Session = Depends(scanner_db),
) -> List[DailyScannerSignal]:
    """Lists generated daily chart pattern BUY signals."""
    query = db.query(DailyScannerSignal)
    if status_filter and status_filter.upper() != "ALL":
        query = query.filter(DailyScannerSignal.status == status_filter.upper())

    if segment and segment.upper() != "ALL":
        query = query.filter(DailyScannerSignal.segment_category == segment.upper())

    if search:
        search_term = f"%{search.strip().upper()}%"
        query = query.filter(
            (DailyScannerSignal.symbol.ilike(search_term))
            | (DailyScannerSignal.company_name.ilike(search_term))
        )

    return query.order_by(desc(DailyScannerSignal.signal_timestamp)).offset(offset).limit(limit).all()


@router.get("/signals/{signal_id}", response_model=DailyScannerSignalResponse)
def get_signal_details(signal_id: str, db: Session = Depends(scanner_db)) -> DailyScannerSignal:
    """Retrieves specific signal details."""
    sig = db.query(DailyScannerSignal).filter(DailyScannerSignal.signal_id == signal_id).first()
    if not sig:
        raise HTTPException(status_code=404, detail="Signal not found.")
    return sig


@router.get("/summary", response_model=DailyScannerSummaryResponse)
def get_scanner_summary(db: Session = Depends(scanner_db)) -> Dict[str, Any]:
    """Returns aggregated Daily Scanner metrics for UI cards and status headers."""
    return scanner_service.get_summary(db)


@router.post("/candles/import")
def import_daily_candle(
    candle_in: CandleDailyInput,
    db: Session = Depends(scanner_db),
) -> Dict[str, Any]:
    """Imports or updates a completed 1-Day candle for a stock."""
    inst = (
        db.query(DailyScannerInstrument)
        .filter(DailyScannerInstrument.symbol == candle_in.symbol)
        .first()
    )
    token = inst.instrument_token if inst else "0"

    rec = scanner_service.record_daily_candle(
        db=db,
        symbol=candle_in.symbol,
        instrument_token=token,
        candle_date=candle_in.candle_date,
        open_=candle_in.open,
        high=candle_in.high,
        low=candle_in.low,
        close=candle_in.close,
        volume=candle_in.volume,
    )
    db.commit()
    return {
        "success": True,
        "symbol": rec.symbol,
        "candle_date": rec.candle_date.isoformat(),
        "is_red": rec.close < rec.open,
        "is_green": rec.close > rec.open,
    }


@router.post("/process-tick")
def process_live_tick(
    tick_in: LiveTickProcessInput,
    db: Session = Depends(scanner_db),
) -> Dict[str, Any]:
    """
    Intrabar tick processing endpoint for monitoring Day 2 high breaches,
    Day 3 breakout triggers, and active signal stop losses.
    SIGNAL ONLY - ABSOLUTELY ZERO BROKER ORDERS.
    """
    # Find instrument by token or symbol
    inst = (
        db.query(DailyScannerInstrument)
        .filter(
            (DailyScannerInstrument.instrument_token == tick_in.token)
            | (DailyScannerInstrument.symbol == tick_in.token)
        )
        .first()
    )
    if not inst:
        raise HTTPException(status_code=404, detail=f"Stock instrument with token/symbol '{tick_in.token}' not found.")

    sig = scanner_service.process_live_tick(
        db=db,
        symbol=inst.symbol,
        price=tick_in.price,
        tick_time=tick_in.timestamp,
    )

    return {
        "success": True,
        "symbol": inst.symbol,
        "live_price": str(tick_in.price),
        "signal_generated": sig is not None,
        "signal_id": sig.signal_id if sig else None,
        "signal_status": sig.status if sig else None,
    }
