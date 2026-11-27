import logging
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record_event
from app.db import SessionLocal, get_db
from app.market_data.provider import MarketDataProvider, simulated_provider
from app.market_data.schemas import (
    CandleBatchResult,
    Candle,
    CandleResponse,
    SimulatedFeedStart,
    SimulatedFeedStatus,
    LiveDataProviderStatus,
)
from app.market_data.service import (
    CandleImportError,
    aggregate_candles,
    detect_missing_candles,
    get_candles,
    parse_candle_csv,
    persist_candles,
    record_to_candle,
    validate_candle_timeframe,
)
from app.market_data.stream import candle_stream
from app.auth.models import AuthSessionRecord, UserRecord
from app.auth.routes import _decode, _expired

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/market-data", tags=["market-data"])


def get_market_data_provider() -> MarketDataProvider:
    return simulated_provider


@router.get("/provider/status", response_model=LiveDataProviderStatus)
def live_data_provider_status() -> LiveDataProviderStatus:
    """Fail closed until a documented, non-broker live data adapter is configured."""
    return LiveDataProviderStatus(
        connected=False,
        provider=None,
        status="disconnected",
        message="No live market data API is connected. Live expiry and contract selection are disabled.",
    )


@router.post("/candles/import", response_model=CandleBatchResult)
def import_historical_csv(
    csv_text: Annotated[str, Body(media_type="text/csv")],
    instrument_id: Annotated[str, Query(min_length=1, max_length=100)],
    timeframe_minutes: Literal[1, 5, 15] = 1,
    db: Session = Depends(get_db),
) -> CandleBatchResult:
    try:
        candles = parse_candle_csv(csv_text)
    except CandleImportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        validate_candle_timeframe(candles, timeframe_minutes)
    except CandleImportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    missing, truncated = detect_missing_candles(candles, timeframe_minutes)
    inserted = persist_candles(db, instrument_id, candles, timeframe_minutes, "historical")
    record_event(db, category="market_data", event="historical_candles_imported",
                 message="Historical CSV candle import processed",
                 instrument_identifier=instrument_id,
                 details={"received": len(candles), "inserted": inserted,
                          "duplicates": len(candles) - inserted,
                          "timeframe_minutes": timeframe_minutes,
                          "missing_count": len(missing), "missing_list_truncated": truncated})
    db.commit()
    return CandleBatchResult(
        instrument_id=instrument_id,
        timeframe_minutes=timeframe_minutes,
        received=len(candles),
        inserted=inserted,
        duplicates=len(candles) - inserted,
        missing_timestamps=missing,
        missing_truncated=truncated,
    )


@router.get("/candles", response_model=list[CandleResponse])
def read_candles(
    instrument_id: Annotated[str, Query(min_length=1, max_length=100)],
    timeframe_minutes: Literal[1, 5, 15] = 1,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=10000)] = 5000,
    db: Session = Depends(get_db),
) -> list[CandleResponse]:
    if start and (start.tzinfo is None or start.utcoffset() is None):
        raise HTTPException(status_code=422, detail="start must include a timezone offset")
    if end and (end.tzinfo is None or end.utcoffset() is None):
        raise HTTPException(status_code=422, detail="end must include a timezone offset")
    if start and end and start >= end:
        raise HTTPException(status_code=422, detail="start must be earlier than end")
    records = get_candles(db, instrument_id, start, end, limit, timeframe_minutes)
    if not records:
        return []
    candles = [record_to_candle(record) for record in records]
    stored_direct_timeframe = bool(records) and all(record.timeframe_minutes == timeframe_minutes for record in records)
    output = candles if stored_direct_timeframe else aggregate_candles(candles, timeframe_minutes)
    sources = {record.source for record in records}
    source = next(iter(sources)) if len(sources) == 1 else "mixed"
    return [
        CandleResponse(
            timestamp=candle.timestamp,
            open=candle.open,
            high=candle.high,
            low=candle.low,
            close=candle.close,
            volume=candle.volume,
            instrument_id=instrument_id,
            timeframe_minutes=timeframe_minutes,
            source=source,
        )
        for candle in output
    ]


@router.post("/simulated/start", response_model=SimulatedFeedStatus)
async def start_simulated_feed(
    request: SimulatedFeedStart,
    provider: MarketDataProvider = Depends(get_market_data_provider),
    db: Session = Depends(get_db),
) -> SimulatedFeedStatus:
    user_id = db.info.get("user_id")
    feed_key = f"{user_id}:{request.instrument_id}"
    started = provider.start(
        feed_key,
        request.initial_price,
        request.interval_seconds,
        lambda _key, candle: persist_and_publish(request.instrument_id, candle, user_id),
    )
    record_event(db, category="market_data", event="simulated_feed_started" if started else "simulated_feed_already_running",
                 message="Simulated market feed start requested",
                 instrument_identifier=request.instrument_id,
                 details={"status": "started" if started else "already_running",
                          "interval_seconds": request.interval_seconds})
    db.commit()
    return SimulatedFeedStatus(
        instrument_id=request.instrument_id,
        status="started" if started else "already_running",
    )


@router.post("/simulated/{instrument_id}/stop", response_model=SimulatedFeedStatus)
async def stop_simulated_feed(
    instrument_id: str,
    provider: MarketDataProvider = Depends(get_market_data_provider),
    db: Session = Depends(get_db),
) -> SimulatedFeedStatus:
    feed_key = f"{db.info.get('user_id')}:{instrument_id}"
    stopped = await provider.stop(feed_key)
    record_event(db, category="market_data", event="simulated_feed_stopped" if stopped else "simulated_feed_not_running",
                 message="Simulated market feed stop requested",
                 instrument_identifier=instrument_id,
                 details={"status": "stopped" if stopped else "not_running"})
    db.commit()
    return SimulatedFeedStatus(
        instrument_id=instrument_id,
        status="stopped" if stopped else "not_running",
    )


async def persist_and_publish(instrument_id: str, candle: Candle, user_id: str | None = None) -> None:
    db = SessionLocal()
    try:
        if user_id:
            db.info["user_id"] = user_id
        inserted = persist_candles(db, instrument_id, [candle], 1, "simulated")
    finally:
        db.close()
    if inserted:
        await candle_stream.publish(
            f"{user_id}:{instrument_id}",
            {
                "type": "candle",
                "instrument_id": instrument_id,
                "timeframe_minutes": 1,
                "source": "simulated",
                **candle.model_dump(mode="json"),
            },
        )


@router.websocket("/stream/{instrument_id}")
async def stream_candles(websocket: WebSocket, instrument_id: str) -> None:
    raw = websocket.cookies.get("nifty_access")
    if not raw:
        await websocket.close(code=4401)
        return
    try:
        claims = _decode(raw, "access")
    except HTTPException:
        await websocket.close(code=4401)
        return
    db = SessionLocal()
    try:
        session_row = db.get(AuthSessionRecord, claims["sid"])
        user = db.get(UserRecord, claims["sub"])
        if not session_row or session_row.revoked_at or _expired(session_row.expires_at) or not user or not user.is_active:
            await websocket.close(code=4401)
            return
        user_id = user.id
    finally:
        db.close()
    stream_key = f"{user_id}:{instrument_id}"
    await websocket.accept()
    await candle_stream.subscribe(stream_key, websocket)
    await websocket.send_json({"type": "connected", "instrument_id": instrument_id})
    try:
        while True:
            message = await websocket.receive_text()
            if message == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    finally:
        await candle_stream.unsubscribe(stream_key, websocket)
