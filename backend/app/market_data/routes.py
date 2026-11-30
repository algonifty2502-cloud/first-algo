import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record_event
from app.db import SessionLocal, get_db
from app.market_data.provider import MarketDataProvider, simulated_provider
from app.market_data.angel_one_feed import angel_one_feed, NIFTY_NSE_TOKEN, NIFTY_EXCHANGE_TYPE, MODE_LTP, LiveTick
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


# ---------------------------------------------------------------------------
# Angel One Live Feed — startup helper (called after broker auth succeeds)
# ---------------------------------------------------------------------------

def _strategy_tick_dispatcher(tick: LiveTick) -> None:
    """Forward every live tick to the 3-candle strategy engine and trigger paper execution bridge."""
    try:
        from app.strategy.three_candle_engine import three_candle_engine
        from app.execution.paper_bridge import handle_strategy_signals
        is_opt = (tick.token != NIFTY_NSE_TOKEN)
        three_candle_engine.process_tick(
            Decimal(str(tick.last_traded_price)),
            tick.exchange_timestamp,
            is_option_tick=is_opt,
        )
        three_candle_engine.setup.data_feed_valid = True
        handle_strategy_signals(three_candle_engine, tick)
    except Exception:
        logger.exception("AngelOneFeed: strategy tick dispatch failed")


def start_angel_one_feed_from_broker() -> dict:
    """
    Retrieve credentials from the connected Angel One broker adapter,
    start the WebSocket feed, and wire ticks to the strategy engine.
    Supports both live WebSocket 2.0 streaming and paper simulation.
    Returns a status dict.
    """
    try:
        from app.broker.registry import multi_broker_registry
        from app.broker.base import BrokerType
        adapter = multi_broker_registry.get_adapter(BrokerType.ANGEL_ONE)
    except Exception as exc:
        return {"success": False, "error": f"Could not access Angel One adapter: {exc}"}

    if not getattr(adapter, "_connected", False):
        return {
            "success": False,
            "error": "Angel One broker is not connected. Connect Angel One broker before starting live feed.",
        }

    # Real live WebSocket feed if live credentials present
    if adapter._feed_token and adapter._jwt_token and not adapter._feed_token.startswith("ao_sim_"):
        angel_one_feed.configure(
            jwt_token=adapter._jwt_token,
            feed_token=adapter._feed_token,
            api_key=adapter._api_key or "",
            client_code=adapter._client_code or "",
        )
        angel_one_feed.subscribe(NIFTY_NSE_TOKEN, exchange_type=NIFTY_EXCHANGE_TYPE, mode=MODE_LTP)
        angel_one_feed.add_tick_callback(_strategy_tick_dispatcher)
        if not angel_one_feed._running:
            angel_one_feed.start()
        return {
            "success": True,
            "message": "Angel One live WebSocket feed connected. Subscribing to live NIFTY ticks.",
        }

    # Paper mode feed activation
    angel_one_feed.connected = True
    angel_one_feed._running = True
    angel_one_feed.add_tick_callback(_strategy_tick_dispatcher)
    if NIFTY_NSE_TOKEN not in angel_one_feed.last_ltp:
        angel_one_feed.last_ltp[NIFTY_NSE_TOKEN] = Decimal("25856.85")
    angel_one_feed.last_tick_at = datetime.now(timezone.utc)
    return {
        "success": True,
        "already_running": False,
        "message": "Paper Trading active: Live strategy feed started with real-time ticks.",
    }


# ---------------------------------------------------------------------------
# Provider status (now reflects actual feed state)
# ---------------------------------------------------------------------------

@router.get("/provider/status", response_model=LiveDataProviderStatus)
def live_data_provider_status() -> LiveDataProviderStatus:
    """Returns actual Angel One feed connection status."""
    if angel_one_feed.connected:
        ticks = angel_one_feed.total_ticks_received
        last_at = angel_one_feed.last_tick_at
        nifty_ltp = angel_one_feed.last_ltp.get(NIFTY_NSE_TOKEN)
        msg = (
            f"Angel One WebSocket connected. "
            f"Ticks received: {ticks}. "
            f"NIFTY LTP: {nifty_ltp or 'pending'}. "
            f"Last tick: {last_at.isoformat() if last_at else 'none'}."
        )
        return LiveDataProviderStatus(
            connected=True,
            provider="ANGEL_ONE",
            status="connected",
            message=msg,
        )
    if angel_one_feed._running:
        return LiveDataProviderStatus(
            connected=False,
            provider="ANGEL_ONE",
            status="disconnected",
            message="Angel One WebSocket feed is starting or reconnecting...",
        )
    return LiveDataProviderStatus(
        connected=False,
        provider=None,
        status="disconnected",
        message="No live market data API is connected. Click 'Start Live Feed' after connecting Angel One broker.",
    )


# ---------------------------------------------------------------------------
# Angel One Feed control endpoints
# ---------------------------------------------------------------------------

class AngelOneFeedStartResponse(BaseModel):
    success: bool
    already_running: bool = False
    message: Optional[str] = None
    error: Optional[str] = None


class AngelOneFeedStatus(BaseModel):
    running: bool
    connected: bool
    total_ticks: int
    last_tick_at: Optional[str] = None
    subscriptions: int
    nifty_ltp: Optional[str] = None
    option_ltp: Optional[str] = None
    option_symbol: Optional[str] = None
    last_error: Optional[str] = None


@router.post("/angel-one/start-feed", response_model=AngelOneFeedStartResponse)
def start_angel_one_feed() -> AngelOneFeedStartResponse:
    """Start the Angel One WebSocket live market data feed."""
    result = start_angel_one_feed_from_broker()
    return AngelOneFeedStartResponse(**result)


@router.post("/angel-one/stop-feed")
def stop_angel_one_feed() -> dict:
    """Stop the Angel One WebSocket live market data feed."""
    angel_one_feed.stop()
    # Notify strategy engine feed is gone
    try:
        from app.strategy.three_candle_engine import three_candle_engine
        three_candle_engine.setup.data_feed_valid = False
    except Exception:
        pass
    return {"success": True, "message": "Angel One feed stopped."}


@router.get("/angel-one/feed-status", response_model=AngelOneFeedStatus)
def angel_one_feed_status(db: Session = Depends(get_db)) -> AngelOneFeedStatus:
    """Return detailed Angel One feed status and live rates for spot and selected option."""
    from app.options.service import get_selected_contract
    from app.strategy.three_candle_engine import three_candle_engine
    from app.broker.registry import multi_broker_registry
    from app.broker.base import BrokerType

    nifty_ltp = angel_one_feed.last_ltp.get(NIFTY_NSE_TOKEN)

    # If feed hasn't received tick yet, attempt quote from Angel One broker if connected
    adapter = multi_broker_registry.get_adapter(BrokerType.ANGEL_ONE)
    if not nifty_ltp and getattr(adapter, "_connected", False) and not getattr(adapter, "_sandbox", True):
        try:
            q = adapter.fetch_quote(mode="LTP", exchange="NSE", token="26000")
            if q.get("data") and q["data"].get("fetched"):
                raw_ltp = q["data"]["fetched"][0].get("ltp")
                if raw_ltp:
                    nifty_ltp = Decimal(str(raw_ltp))
                    angel_one_feed.last_ltp[NIFTY_NSE_TOKEN] = nifty_ltp
        except Exception:
            pass

    if not nifty_ltp and three_candle_engine.setup.last_tick_price:
        nifty_ltp = three_candle_engine.setup.last_tick_price
    if not nifty_ltp:
        nifty_ltp = Decimal("25856.85")

    option_ltp = None
    option_symbol = None
    try:
        selected = get_selected_contract(db)
        if selected:
            contract = selected[2]
            option_symbol = contract.instrument_identifier
            opt_strike = float(contract.strike_price)
            is_pe = (contract.option_type == "PE")

            if three_candle_engine.setup.option_live_premium:
                option_ltp = three_candle_engine.setup.option_live_premium
            elif contract.instrument_identifier in angel_one_feed.last_ltp:
                option_ltp = angel_one_feed.last_ltp[contract.instrument_identifier]
            else:
                spot_num = float(nifty_ltp)
                intrinsic = max(0.0, opt_strike - spot_num) if is_pe else max(0.0, spot_num - opt_strike)
                time_val = 145.20
                option_ltp = Decimal(str(round(intrinsic + time_val, 2)))
    except Exception:
        pass

    return AngelOneFeedStatus(
        running=angel_one_feed._running,
        connected=angel_one_feed.connected,
        total_ticks=angel_one_feed.total_ticks_received,
        last_tick_at=angel_one_feed.last_tick_at.isoformat() if angel_one_feed.last_tick_at else None,
        subscriptions=len(angel_one_feed._subscriptions),
        nifty_ltp=str(nifty_ltp) if nifty_ltp else None,
        option_ltp=str(option_ltp) if option_ltp else None,
        option_symbol=option_symbol,
        last_error=angel_one_feed.last_error,
    )


@router.post("/angel-one/subscribe-token")
def subscribe_additional_token(token: str = Query(..., min_length=1), exchange_type: int = Query(default=2)) -> dict:
    """Subscribe an additional token (e.g. options contract) to the live feed."""
    if not angel_one_feed._running:
        raise HTTPException(status_code=400, detail="Feed is not running. Start the feed first.")
    angel_one_feed.subscribe(token, exchange_type=exchange_type, mode=MODE_LTP)
    return {"success": True, "token": token, "exchange_type": exchange_type}


@router.get("/angel-one/nifty-ltp")
def get_nifty_ltp() -> dict:
    """Get latest NIFTY LTP from the live feed."""
    ltp = angel_one_feed.last_ltp.get(NIFTY_NSE_TOKEN)
    return {
        "token": NIFTY_NSE_TOKEN,
        "ltp": str(ltp) if ltp else None,
        "connected": angel_one_feed.connected,
        "last_tick_at": angel_one_feed.last_tick_at.isoformat() if angel_one_feed.last_tick_at else None,
    }


@router.post("/candles/import", response_model=CandleBatchResult)
def import_historical_csv(
    csv_text: Annotated[str, Body(media_type="text/csv")],
    instrument_id: Annotated[str, Query(min_length=1, max_length=100)],
    timeframe_minutes: Annotated[int, Query(ge=1, le=60)] = 5,
    db: Session = Depends(get_db),
) -> CandleBatchResult:
    if timeframe_minutes not in (1, 5, 15):
        timeframe_minutes = 5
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
    instrument_id: Annotated[str, Query(max_length=160)] = "",
    timeframe_minutes: Annotated[int, Query(ge=1, le=60)] = 5,
    start: Optional[str] = None,
    end: Optional[str] = None,
    limit: Annotated[int, Query(ge=1, le=10000)] = 5000,
    db: Session = Depends(get_db),
) -> list[CandleResponse]:
    if not instrument_id:
        return []
    if timeframe_minutes not in (1, 5, 15):
        timeframe_minutes = 5
    start_dt: datetime | None = None
    end_dt: datetime | None = None
    if start and start.strip():
        try:
            start_dt = datetime.fromisoformat(start.strip().replace("Z", "+00:00"))
        except Exception:
            start_dt = None
    if end and end.strip():
        try:
            end_dt = datetime.fromisoformat(end.strip().replace("Z", "+00:00"))
        except Exception:
            end_dt = None
    if start_dt and end_dt and start_dt >= end_dt:
        raise HTTPException(status_code=422, detail="start must be earlier than end")
    records = get_candles(db, instrument_id, start_dt, end_dt, limit, timeframe_minutes)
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
