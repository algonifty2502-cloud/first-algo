import logging
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record_event
from app.db import SessionLocal, get_db
from app.market_data.models import CandleRecord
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
ws_router = APIRouter(prefix="/api/v1/market-data", tags=["market-data-stream"])


def get_market_data_provider() -> MarketDataProvider:
    return simulated_provider


# ---------------------------------------------------------------------------
# Angel One Live Feed — startup helper (called after broker auth succeeds)
# ---------------------------------------------------------------------------

def _payload_completed_candle(payload: dict):
    completed = payload.get("completed_candle")
    if not completed:
        return None
    from app.strategy.three_candle_engine import CandleData

    ts = datetime.fromisoformat(completed["timestamp"])
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return CandleData(
        open=Decimal(str(completed["open"])),
        high=Decimal(str(completed["high"])),
        low=Decimal(str(completed["low"])),
        close=Decimal(str(completed["close"])),
        timestamp=ts,
        volume=int(completed.get("volume") or 0),
    )


_SESSION_OPEN = (9, 15)
_SESSION_CLOSE = (15, 30)


def _in_market_session(dt: Optional[datetime]) -> bool:
    """True on NSE trading days (no weekends, no holidays) for 09:15 <= IST time < 15:30."""
    if dt is None:
        return True
    from zoneinfo import ZoneInfo

    from app.core.market_calendar import is_trading_day

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ist = dt.astimezone(ZoneInfo("Asia/Kolkata"))
    if not is_trading_day(ist.date()):
        return False
    hm = (ist.hour, ist.minute)
    return _SESSION_OPEN <= hm < _SESSION_CLOSE


def _session_candle(candle):
    """A completed candle reaches the strategy only if its 5-minute bucket is inside the session."""
    return candle if candle is not None and _in_market_session(candle.timestamp) else None


def _strategy_tick_dispatcher(tick: LiveTick) -> None:
    """Forward every live tick and completed 5m candle to active dual CE/PE and legacy strategy engines."""
    try:
        from app.strategy.three_candle_engine import three_candle_engine
        from app.strategy.user_strategy_registry import (
            get_active_dual_engine_contexts,
            get_active_user_strategy_engines,
        )
        from app.execution.paper_bridge import handle_strategy_signals
        from app.market_data.candle_aggregator import candle_aggregator

        from app.execution.live_state import is_live_now

        # Random paper-simulation prices never reach the engines of a user trading LIVE.
        simulated = angel_one_feed.simulated

        is_opt = (tick.token != NIFTY_NSE_TOKEN)
        tick_price = Decimal(str(tick.last_traded_price))
        # Pre-open / post-close / weekend ticks still update prices and candles for display, but
        # never start a setup or an entry; an open position keeps its SL / target protection.
        in_session = _in_market_session(tick.exchange_timestamp or tick.received_at)

        # Users running the dual CE/PE algo trade ONLY on their selected strikes' own live rate.
        # Their legacy NIFTY-index engine must never open a trade; it is only kept alive to
        # protect (SL / target / square-off) a position it may already hold.
        dual_contexts = get_active_dual_engine_contexts()
        dual_user_ids = {uid for uid, _engines, _b in dual_contexts}
        if simulated:
            dual_contexts = [c for c in dual_contexts if not is_live_now(c[0])]

        def _legacy_may_act(uid: str, eng) -> bool:
            if simulated and is_live_now(uid):
                return False
            return uid not in dual_user_ids or bool(eng.setup.has_active_position)

        if not is_opt:
            if not simulated:
                from app.market_data import nifty_history

                nifty_history.note(tick_price, tick.exchange_timestamp or tick.received_at)
            nifty_payload = candle_aggregator.process_tick(tick, instrument_override="NIFTY 50")
            nifty_completed = _session_candle(_payload_completed_candle(nifty_payload))
            if nifty_completed is not None:
                three_candle_engine.process_candle(nifty_completed)
            three_candle_engine.process_tick(
                tick_price,
                tick.exchange_timestamp,
                is_option_tick=False,
            )

            # Dispatch NIFTY index tick to legacy user engines
            for user_id, user_engine in get_active_user_strategy_engines().items():
                if not _legacy_may_act(user_id, user_engine):
                    continue
                if not in_session and not user_engine.setup.has_active_position:
                    continue
                try:
                    if nifty_completed is not None:
                        user_engine.process_candle(nifty_completed)
                    user_engine.process_tick(tick_price, tick.exchange_timestamp, is_option_tick=False)
                    handle_strategy_signals(user_engine, tick, user_id=user_id, background=True)
                except Exception as user_exc:
                    logger.error("Error executing NIFTY tick for user %s: %s", user_id, user_exc)

            # Auto-strike: a running leg follows the ATM in full hundreds (in background).
            try:
                from app.strategy.auto_strike import on_index_tick

                on_index_tick(tick_price, skip_live=simulated)
            except Exception as auto_exc:
                logger.error("Auto-strike check failed: %s", auto_exc)
            # A bound strike that sends no ticks gets its subscription sent again.
            try:
                from app.market_data.tick_watchdog import check as check_bound_ticks

                check_bound_ticks(tick.exchange_timestamp or tick.received_at)
            except Exception as wd_exc:
                logger.error("Tick watchdog failed: %s", wd_exc)
            return

        # Option tick: resolve contract symbol & aggregate its independent 5m candles
        from app.options.live_market_service import live_option_service
        inst = live_option_service.get_instrument_by_token(tick.token)
        opt_id = inst["symbol"] if inst else candle_aggregator.get_instrument_id_for_token(tick.token)
        if opt_id == tick.token:
            opt_id = three_candle_engine.setup.selected_contract_id or f"NIFTY_OPT_{tick.token}"

        payload_cache: dict[str, dict] = {}
        opt_payload = candle_aggregator.process_tick(tick, instrument_override=opt_id)
        payload_cache[opt_id] = opt_payload
        opt_completed = _session_candle(_payload_completed_candle(opt_payload))

        three_candle_engine.process_tick(tick_price, tick.exchange_timestamp, is_option_tick=True)

        # Dual CE & PE simultaneous strategy evaluation (in-memory sub-ms detection + instant execution)
        from app.market_data import official_candles
        from app.strategy.algo_state import enabled_sides

        for user_id, side_engines, bindings in dual_contexts:
            side_on = enabled_sides(user_id)
            for side in ("CE", "PE"):
                side_engine = side_engines.get(side)
                if side_engine is None:
                    continue
                # Leg switched OFF by the user: no new setups or entries on it. A position it
                # already holds keeps getting ticks so its SL / target still protect it.
                if not side_on.get(side, True) and not side_engine.setup.has_active_position:
                    continue
                if not in_session and not side_engine.setup.has_active_position:
                    continue
                if not side_engine.setup.data_feed_valid and not side_engine.setup.has_active_position:
                    continue
                meta = bindings.get(side, {})
                bound_token = str(meta.get("token")) if meta.get("token") else None
                bound_symbol = meta.get("symbol") or side_engine.setup.selected_contract_id

                # Match either by exact NFO token OR SIM_OPT fallback during synthetic paper sim
                matches_leg = (
                    (bound_token and str(tick.token) == bound_token)
                    or (bound_symbol and opt_id == bound_symbol)
                    or (tick.token == "SIM_OPT" and side == "CE")
                )
                if not matches_leg:
                    continue
                # The strike is being changed at this very moment: a price of the old one must not
                # reach a leg that already stands on the new one.
                on_symbol = side_engine.setup.selected_contract_id
                if (bound_symbol and on_symbol and on_symbol != bound_symbol
                        and not side_engine.setup.has_active_position):
                    continue

                try:
                    side_engine.setup.option_live_premium = tick_price
                    completed_bar = opt_completed
                    if bound_symbol and bound_symbol != opt_id:
                        if bound_symbol not in payload_cache:
                            payload_cache[bound_symbol] = candle_aggregator.process_tick(tick, instrument_override=bound_symbol)
                        completed_bar = _session_candle(_payload_completed_candle(payload_cache[bound_symbol]))

                    lots = max(1, int(meta.get("lots", 1)))

                    # PAPER position open at a bucket close: check the official candle for a target /
                    # SL touch the sampled ticks may have missed (runs in the background).
                    if completed_bar is not None and side_engine.setup.has_active_position and bound_token:
                        official_candles.check_open_position_candle(user_id, side, side_engine, bound_token, completed_bar)

                    # Leg waiting for Angel One's official candle: keep this tick for replay.
                    if official_candles.buffer_if_held(user_id, side, tick):
                        continue

                    # Bucket closed and no open position: feed the engine Angel One's exact OHLC
                    # instead of the tick-built candle (ticks are held for ~1-2 s meanwhile).
                    if (
                        completed_bar is not None
                        and not side_engine.setup.has_active_position
                        and bound_token
                        and official_candles.source_available(user_id)
                    ):
                        def _apply(candle, held_tick, _eng=side_engine, _uid=user_id, _side=side, _lots=lots,
                                   _symbol=on_symbol):
                            if _eng.setup.selected_contract_id != _symbol:
                                return  # the strike was changed meanwhile
                            if candle is not None:
                                _eng.process_candle(candle)
                            _eng.process_tick(Decimal(str(held_tick.last_traded_price)), held_tick.exchange_timestamp, is_option_tick=False)
                            handle_strategy_signals(_eng, held_tick, user_id=_uid, side=_side, lots=_lots, background=True)

                        official_candles.hold_for_official_candle(user_id, side, bound_token, completed_bar, tick, _apply)
                        continue

                    if completed_bar is not None:
                        side_engine.process_candle(completed_bar)
                    from app.execution.live_safety import exit_price

                    # LIVE position: the waiting buyers / sellers can show that a level is reached
                    # although no trade at it was sent to us. Everyone else gets the tick's price.
                    side_engine.process_tick(exit_price(user_id, side, side_engine.setup, tick_price,
                                                        getattr(tick, "book", None)),
                                             tick.exchange_timestamp, is_option_tick=False)
                    handle_strategy_signals(side_engine, tick, user_id=user_id, side=side, lots=lots, background=True)
                except Exception as leg_exc:
                    logger.error("Error executing %s strategy tick for user %s: %s", side, user_id, leg_exc)

        # Preserve legacy user_engine option premium tracking
        for user_id, user_engine in get_active_user_strategy_engines().items():
            if not _legacy_may_act(user_id, user_engine):
                continue
            if not in_session and not user_engine.setup.has_active_position:
                continue
            try:
                user_opt_id = user_engine.setup.selected_contract_id
                if user_opt_id and user_opt_id != opt_id and user_opt_id not in payload_cache:
                    candle_aggregator.process_tick(tick, instrument_override=user_opt_id)
                user_engine.process_tick(tick_price, tick.exchange_timestamp, is_option_tick=True)
                handle_strategy_signals(user_engine, tick, user_id=user_id, background=True)
            except Exception as user_exc:
                logger.error("Error executing option tick for user %s: %s", user_id, user_exc)

    except Exception:
        logger.exception("AngelOneFeed: strategy tick dispatch failed")


def _real_session_adapter() -> Any:
    """An Angel One adapter of any user with a real session and feed token, else None."""
    from app.broker import registry as broker_registry
    from app.broker.base import BrokerType
    from app.market_data.official_candles import _is_live_session

    with broker_registry._REGISTRY_LOCK:
        regs = list(broker_registry._user_broker_registries.values())
    for reg in regs:
        candidate = reg.get_adapter(BrokerType.ANGEL_ONE)
        feed_token = str(getattr(candidate, "_feed_token", None) or "")
        if _is_live_session(candidate) and feed_token and not feed_token.startswith("ao_sim_"):
            return candidate
    return None


def start_angel_one_feed_from_broker(
    user_id: Optional[str] = None,
    adapter: Any = None,
) -> dict:
    """
    Retrieve credentials from the user's connected Angel One broker adapter,
    start the WebSocket feed, and wire ticks to the strategy engine.
    Supports both live WebSocket 2.0 streaming and paper simulation.
    Returns a status dict.
    """
    try:
        if adapter is None:
            from app.broker.registry import get_user_broker_registry
            from app.broker.base import BrokerType
            registry = get_user_broker_registry(user_id)
            adapter = registry.get_adapter(BrokerType.ANGEL_ONE)
    except Exception as exc:
        return {"success": False, "error": f"Could not access Angel One adapter: {exc}"}

    if not getattr(adapter, "_connected", False):
        return {
            "success": False,
            "error": "Angel One broker is not connected. Connect Angel One broker before starting live feed.",
        }

    # Ensure user's dual CE & PE contracts & tokens are bound and subscribed before feed starts
    subscribed_opt_tokens: list[str] = []
    if user_id:
        try:
            from app.strategy.user_strategy_registry import bind_user_dual_contracts

            bindings = bind_user_dual_contracts(user_id=user_id)
            for side in ("CE", "PE"):
                tok = bindings.get(side, {}).get("token")
                if tok:
                    subscribed_opt_tokens.append(str(tok))
        except Exception as bind_exc:
            logger.debug("Could not pre-bind CE/PE tokens for user %s: %s", user_id, bind_exc)

    # Real live WebSocket feed if live credentials present
    if adapter._feed_token and adapter._jwt_token and not adapter._feed_token.startswith("ao_sim_"):
        angel_one_feed.configure(
            jwt_token=adapter._jwt_token,
            feed_token=adapter._feed_token,
            api_key=adapter._api_key or "",
            client_code=adapter._client_code or "",
        )
        angel_one_feed.subscribe(NIFTY_NSE_TOKEN, exchange_type=NIFTY_EXCHANGE_TYPE, mode=MODE_LTP)
        for tok in subscribed_opt_tokens:
            angel_one_feed.subscribe(tok, exchange_type=2, mode=MODE_LTP)
        angel_one_feed.add_tick_callback(_strategy_tick_dispatcher)
        if angel_one_feed._running and angel_one_feed.simulated:
            logger.warning("Real Angel One session available: stopping the simulated price feed")
            angel_one_feed.stop()
        if not angel_one_feed._running:
            angel_one_feed.start()
        return {
            "success": True,
            "message": "Angel One live WebSocket feed connected. Subscribing to live NIFTY, CE, and PE ticks.",
        }

    # Someone else is connected with a real session: everybody gets the real market prices, never
    # random ones (the feed is shared by all users).
    real = _real_session_adapter() if not angel_one_feed._running else None
    if real is not None and real is not adapter:
        for tok in subscribed_opt_tokens:
            angel_one_feed.subscribe(tok, exchange_type=2, mode=MODE_LTP)
        return start_angel_one_feed_from_broker(adapter=real)

    # Paper mode feed activation with sub-second simulated ticks for NIFTY + CE + PE
    angel_one_feed.subscribe(NIFTY_NSE_TOKEN, exchange_type=NIFTY_EXCHANGE_TYPE, mode=MODE_LTP)
    for tok in subscribed_opt_tokens:
        angel_one_feed.subscribe(tok, exchange_type=2, mode=MODE_LTP)
    angel_one_feed.add_tick_callback(_strategy_tick_dispatcher)
    angel_one_feed.start_paper_simulation()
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
    ce_ltp: Optional[str] = None
    ce_symbol: Optional[str] = None
    pe_ltp: Optional[str] = None
    pe_symbol: Optional[str] = None
    # Exchange lot size of the resolved CE / PE contract (Angel One scrip master).
    ce_lot_size: Optional[int] = None
    pe_lot_size: Optional[int] = None
    last_error: Optional[str] = None


@router.post("/angel-one/start-feed", response_model=AngelOneFeedStartResponse)
def start_angel_one_feed(db: Session = Depends(get_db)) -> AngelOneFeedStartResponse:
    """Start the Angel One WebSocket live market data feed."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    result = start_angel_one_feed_from_broker(user_id=user_id)
    return AngelOneFeedStartResponse(**result)


def _feed_users(except_user: Optional[str]) -> list[str]:
    """Other users whose running algo or open position needs the shared price feed."""
    from app.strategy.user_strategy_registry import get_active_dual_engine_contexts

    return [uid for uid, _engines, _b in get_active_dual_engine_contexts() if uid != except_user]


def release_feed(user_id: Optional[str], client_code: Optional[str]) -> None:
    """A user disconnected Angel One. The feed is shared: stop it only when nobody else needs it."""
    if _feed_users(user_id) and angel_one_feed._running and not angel_one_feed.simulated:
        if angel_one_feed._client_code != client_code:
            return  # it runs on someone else's login
        other = _real_session_adapter()
        if other is not None:
            angel_one_feed.configure(other._jwt_token, other._feed_token, other._api_key or "", other._client_code or "")
            angel_one_feed.reconnect()
            logger.warning("Price feed moved to another connected Angel One login")
            return
    angel_one_feed.stop()


@router.post("/angel-one/stop-feed")
def stop_angel_one_feed(db: Session = Depends(get_db)) -> dict:
    """Stop the Angel One WebSocket live market data feed for the current session."""
    from app.execution.live_state import real_exposure

    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    if real_exposure(user_id):
        raise HTTPException(status_code=409, detail="A REAL position is open: its stop loss needs the live feed.")
    if _feed_users(user_id):
        raise HTTPException(status_code=409, detail="Another user's algo is using this live feed, so it stays on.")
    try:
        if user_id:
            from app.strategy.user_strategy_registry import get_user_strategy_engine
            get_user_strategy_engine(user_id, db=db).setup.data_feed_valid = False
        else:
            from app.strategy.three_candle_engine import three_candle_engine
            three_candle_engine.setup.data_feed_valid = False
    except Exception:
        pass
    angel_one_feed.stop()
    return {"success": True, "message": "Angel One feed stopped."}


def _lot_size_of(inst: dict) -> Optional[int]:
    try:
        size = int(float(inst.get("lotsize") or 0))
    except (TypeError, ValueError):
        return None
    return size if size > 0 else None


@router.get("/angel-one/feed-status", response_model=AngelOneFeedStatus)
def angel_one_feed_status(
    ce_strike: Optional[float] = None,
    pe_strike: Optional[float] = None,
    expiry: Optional[str] = None,
    ce_lots: Optional[int] = None,
    pe_lots: Optional[int] = None,
    apply_selection: bool = False,
    db: Session = Depends(get_db),
) -> AngelOneFeedStatus:
    """Return detailed Angel One feed status and simultaneous live rates for spot, NIFTY CE, and NIFTY PE."""
    from app.options.service import get_selected_contract
    from app.strategy.three_candle_engine import three_candle_engine
    from app.strategy.user_strategy_registry import get_user_strategy_engine
    from app.broker.registry import get_user_broker_registry
    from app.broker.base import BrokerType
    from app.options.live_market_service import live_option_service

    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    broker_reg = get_user_broker_registry(user_id, db=db)
    adapter = broker_reg.get_adapter(BrokerType.ANGEL_ONE)
    user_engine = get_user_strategy_engine(user_id, db=db) if user_id else three_candle_engine
    is_live_adapter = getattr(adapter, "_connected", False) and (
        getattr(adapter, "_live_authenticated", False) or not getattr(adapter, "_sandbox", True)
    )

    nifty_ltp = angel_one_feed.last_ltp.get(NIFTY_NSE_TOKEN)
    if not nifty_ltp and user_engine.setup.last_tick_price:
        nifty_ltp = user_engine.setup.last_tick_price

    option_ltp = None
    option_symbol = None
    opt_token = None
    ce_ltp = None
    ce_symbol = None
    ce_token = None
    pe_ltp = None
    pe_symbol = None
    pe_token = None
    ce_lot_size: Optional[int] = None
    pe_lot_size: Optional[int] = None

    try:
        selected = get_selected_contract(db)
        selected_contract = selected[2] if selected else None
        if selected_contract:
            option_symbol = selected_contract.instrument_identifier

        # Determine active expiry + strikes for simultaneous CE & PE live resolution
        active_expiry = expiry
        if not active_expiry and selected_contract and getattr(selected_contract, "expiry", None):
            active_expiry = selected_contract.expiry.strftime("%Y-%m-%d")
        if not active_expiry:
            live_exps = live_option_service.get_live_expiries(count=1)
            if live_exps:
                active_expiry = live_exps[0].date

        spot_atm = float(round(float(nifty_ltp) / 50.0) * 50) if nifty_ltp else 25450.0
        eff_ce_strike = ce_strike
        if eff_ce_strike is None:
            if selected_contract and selected_contract.option_type == "CE":
                eff_ce_strike = float(selected_contract.strike_price)
            else:
                eff_ce_strike = spot_atm

        eff_pe_strike = pe_strike
        if eff_pe_strike is None:
            if selected_contract and selected_contract.option_type == "PE":
                eff_pe_strike = float(selected_contract.strike_price)
            else:
                eff_pe_strike = eff_ce_strike

        if active_expiry:
            ce_inst = live_option_service.find_nearest_contract(eff_ce_strike, active_expiry, "CE")
            if ce_inst:
                ce_symbol = ce_inst["symbol"]
                ce_lot_size = _lot_size_of(ce_inst)
                ce_token = str(ce_inst["token"])
                ce_ltp = angel_one_feed.last_ltp.get(ce_token) or angel_one_feed.last_ltp.get(ce_symbol)

            pe_inst = live_option_service.find_nearest_contract(eff_pe_strike, active_expiry, "PE")
            if pe_inst:
                pe_symbol = pe_inst["symbol"]
                pe_lot_size = _lot_size_of(pe_inst)
                pe_token = str(pe_inst["token"])
                pe_ltp = angel_one_feed.last_ltp.get(pe_token) or angel_one_feed.last_ltp.get(pe_symbol)

        if option_symbol:
            inst = live_option_service.get_instrument_by_symbol(option_symbol)
            opt_token = str(inst["token"]) if inst else None
            if opt_token and opt_token in angel_one_feed.last_ltp:
                option_ltp = angel_one_feed.last_ltp[opt_token]
            elif option_symbol in angel_one_feed.last_ltp:
                option_ltp = angel_one_feed.last_ltp[option_symbol]
            elif user_engine.setup.option_live_premium:
                option_ltp = user_engine.setup.option_live_premium
                if ce_symbol == option_symbol and not ce_ltp:
                    ce_ltp = option_ltp
                if pe_symbol == option_symbol and not pe_ltp:
                    pe_ltp = option_ltp

        # Keep user dual CE/PE strategy engines synchronized with active Overview strike/expiry selections.
        # While the algo is running, background polls (from any device/tab) never re-bind it; only an
        # explicit user edit (apply_selection) moves the running algo to the new strike/lots.
        algo_running = False
        if user_id:
            try:
                from app.strategy.algo_state import is_algo_running

                algo_running = is_algo_running(user_id, db)
            except Exception:
                algo_running = False
        if user_id and (not algo_running or apply_selection) and (ce_strike is not None or pe_strike is not None or expiry is not None or ce_lots is not None or pe_lots is not None):
            try:
                from app.strategy.user_strategy_registry import bind_user_dual_contracts

                bind_user_dual_contracts(
                    user_id=user_id,
                    db=db,
                    ce_strike=ce_strike,
                    pe_strike=pe_strike,
                    expiry=expiry,
                    ce_lots=ce_lots,
                    pe_lots=pe_lots,
                )
                if algo_running:
                    from app.strategy.algo_state import set_algo_running

                    set_algo_running(
                        user_id,
                        True,
                        db,
                        ce_strike=ce_strike,
                        pe_strike=pe_strike,
                        expiry=expiry,
                        ce_lots=ce_lots,
                        pe_lots=pe_lots,
                    )
            except Exception:
                pass

        # Subscribe active selected option, CE, and PE tokens simultaneously on live feed
        if angel_one_feed._running:
            subscribed_tokens = {
                str(t)
                for sub in angel_one_feed._subscriptions
                for t in sub.get("tokens", [])
            }
            for tok in (opt_token, ce_token, pe_token):
                if tok and tok not in subscribed_tokens:
                    try:
                        angel_one_feed.subscribe(tok, exchange_type=2, mode=MODE_LTP)
                        subscribed_tokens.add(tok)
                    except Exception:
                        pass
    except Exception:
        pass

    # Warm missing spot / CE / PE REST quotes asynchronously without blocking HTTP response
    missing_opt_tokens = [
        tok
        for tok, val in ((ce_token, ce_ltp), (pe_token, pe_ltp), (opt_token, option_ltp))
        if tok and not val
    ]
    # Preserve order and deduplicate
    missing_opt_tokens = list(dict.fromkeys(missing_opt_tokens))
    if is_live_adapter and (not nifty_ltp or missing_opt_tokens):
        import threading
        import time

        now_mono = time.monotonic()
        last_warmup = getattr(angel_one_feed, "_last_quote_warmup", 0.0)
        warmed_set = getattr(angel_one_feed, "_warmed_tokens", set())
        has_new_token = any(tok not in warmed_set for tok in missing_opt_tokens)
        if has_new_token or (now_mono - last_warmup >= 2.5):
            angel_one_feed._last_quote_warmup = now_mono
            angel_one_feed._warmed_tokens = warmed_set | set(missing_opt_tokens)
            need_nifty = not nifty_ltp

            def _bg_quote_warmup() -> None:
                if need_nifty:
                    try:
                        q = adapter.fetch_quote(mode="LTP", exchange="NSE", token="26000")
                        if q.get("data") and q["data"].get("fetched"):
                            raw_ltp = q["data"]["fetched"][0].get("ltp")
                            if raw_ltp:
                                angel_one_feed.last_ltp[NIFTY_NSE_TOKEN] = Decimal(str(raw_ltp))
                    except Exception:
                        pass
                for tok in missing_opt_tokens:
                    try:
                        q = adapter.fetch_quote(mode="LTP", exchange="NFO", token=tok)
                        if q.get("data") and q["data"].get("fetched"):
                            raw_opt_ltp = q["data"]["fetched"][0].get("ltp")
                            if raw_opt_ltp:
                                opt_val = Decimal(str(raw_opt_ltp))
                                angel_one_feed.last_ltp[tok] = opt_val
                                _strategy_tick_dispatcher(
                                    LiveTick(
                                        token=str(tok),
                                        exchange_type=2,
                                        last_traded_price=opt_val,
                                        exchange_timestamp=datetime.now(timezone.utc),
                                    )
                                )
                    except Exception:
                        pass

            threading.Thread(target=_bg_quote_warmup, daemon=True).start()

    return AngelOneFeedStatus(
        running=angel_one_feed._running,
        connected=angel_one_feed.connected,
        total_ticks=angel_one_feed.total_ticks_received,
        last_tick_at=angel_one_feed.last_tick_at.isoformat() if angel_one_feed.last_tick_at else None,
        subscriptions=len(angel_one_feed._subscriptions),
        nifty_ltp=str(nifty_ltp) if nifty_ltp else None,
        option_ltp=str(option_ltp) if option_ltp else None,
        option_symbol=option_symbol,
        ce_ltp=str(ce_ltp) if ce_ltp else None,
        ce_symbol=ce_symbol,
        pe_ltp=str(pe_ltp) if pe_ltp else None,
        pe_symbol=pe_symbol,
        ce_lot_size=ce_lot_size,
        pe_lot_size=pe_lot_size,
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


def _seed_intraday_candles(db: Session, instrument_id: str, timeframe_minutes: int = 5) -> list[CandleRecord]:
    """Generates and persists realistic session intraday candles for the requested instrument if none exist."""
    now_utc = datetime.now(timezone.utc)
    session_start = now_utc.replace(hour=3, minute=45, second=0, microsecond=0)
    if now_utc < session_start:
        session_start -= timedelta(days=1)

    num_bars = 36
    is_option = bool("CE" in instrument_id or "PE" in instrument_id)
    if is_option:
        base_price = Decimal("148.50")
    else:
        base_price = Decimal("25856.85")

    candles: list[Candle] = []
    current_price = base_price

    for i in range(num_bars):
        bar_time = session_start + timedelta(minutes=i * timeframe_minutes)
        delta_pct = Decimal(str(((hash((instrument_id, i)) % 21) - 10) / 1000.0))
        open_price = current_price
        close_price = (open_price * (Decimal("1") + delta_pct)).quantize(Decimal("0.05"))
        if is_option:
            close_price = max(Decimal("10.00"), close_price)
        wick_hi = abs(open_price * Decimal("0.003")).quantize(Decimal("0.05"))
        wick_lo = abs(open_price * Decimal("0.003")).quantize(Decimal("0.05"))
        high_price = max(open_price, close_price) + wick_hi
        low_price = max(Decimal("0.05"), min(open_price, close_price) - wick_lo)
        vol = 8000 + (abs(hash((instrument_id, i * 7))) % 25000)

        candles.append(
            Candle(
                timestamp=bar_time,
                open=open_price,
                high=high_price,
                low=low_price,
                close=close_price,
                volume=vol,
            )
        )
        current_price = close_price

    persist_candles(db, instrument_id, candles, timeframe_minutes, "simulated")
    return get_candles(db, instrument_id, None, None, 5000, timeframe_minutes)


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
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=timezone.utc)
        except Exception:
            start_dt = None
    if end and end.strip():
        try:
            end_dt = datetime.fromisoformat(end.strip().replace("Z", "+00:00"))
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)
        except Exception:
            end_dt = None
    if start_dt and end_dt and start_dt >= end_dt:
        raise HTTPException(status_code=422, detail="start must be earlier than end")
    from app.execution.live_state import is_live_now

    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    records = get_candles(db, instrument_id, start_dt, end_dt, limit, timeframe_minutes)
    if not records:
        try:
            from app.broker.registry import get_user_broker_registry
            from app.broker.base import BrokerType
            from app.options.live_market_service import live_option_service

            adapter = get_user_broker_registry(user_id, db=db).get_adapter(BrokerType.ANGEL_ONE)
            is_live_adapter = getattr(adapter, "_connected", False) and (
                getattr(adapter, "_live_authenticated", False) or not getattr(adapter, "_sandbox", True)
            )
            if is_live_adapter:
                if instrument_id == "NIFTY 50":
                    token = "26000"
                    exchange = "NSE"
                else:
                    inst = live_option_service.get_instrument_by_symbol(instrument_id)
                    token = inst["token"] if inst else None
                    exchange = "NFO"

                if token:
                    interval_map = {1: "ONE_MINUTE", 5: "FIVE_MINUTE", 15: "FIFTEEN_MINUTE"}
                    hist = adapter.fetch_historical_candles(
                        exchange=exchange,
                        symbol_token=token,
                        interval=interval_map.get(timeframe_minutes, "FIVE_MINUTE"),
                        live=is_live_now(user_id),
                    )
                    if hist:
                        from app.market_data.schemas import Candle
                        parsed = [
                            Candle(
                                timestamp=datetime.fromisoformat(h["timestamp"].replace("Z", "+00:00")),
                                open=Decimal(str(h["open"])),
                                high=Decimal(str(h["high"])),
                                low=Decimal(str(h["low"])),
                                close=Decimal(str(h["close"])),
                                volume=h["volume"],
                            )
                            for h in hist
                        ]
                        persist_candles(db, instrument_id, parsed, timeframe_minutes, "angel_one")
                        records = get_candles(db, instrument_id, start_dt, end_dt, limit, timeframe_minutes)
        except Exception as exc:
            logger.warning("Historical candle fetch from Angel One failed: %s", exc)

    if not records and not is_live_now(user_id):  # LIVE never shows made-up candles
        records = _seed_intraday_candles(db, instrument_id, timeframe_minutes)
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


@router.get("/live-state")
def get_live_market_state(
    instrument_id: Annotated[str, Query(max_length=160)] = "NIFTY 50",
) -> dict[str, Any]:
    """Retrieve live market state, current 5m candle, countdown and tick info."""
    from app.market_data.candle_aggregator import candle_aggregator
    return candle_aggregator.get_live_state(instrument_id)


@ws_router.websocket("/stream/{instrument_id}")
async def stream_candles(websocket: WebSocket, instrument_id: str) -> None:
    raw = websocket.query_params.get("token") or websocket.cookies.get("nifty_access")
    user_id = None
    if raw:
        try:
            claims = _decode(raw, "access")
            db = SessionLocal()
            try:
                session_row = db.get(AuthSessionRecord, claims["sid"])
                user = db.get(UserRecord, claims["sub"])
                if session_row and not session_row.revoked_at and not _expired(session_row.expires_at) and user and user.is_active:
                    user_id = user.id
            finally:
                db.close()
        except Exception:
            pass

    if instrument_id.startswith("user:") and instrument_id != f"user:{user_id}":
        await websocket.close(code=4403, reason="Forbidden: Cannot subscribe to another user's private channel")
        return

    await websocket.accept()
    await candle_stream.subscribe(instrument_id, websocket)
    if user_id:
        await candle_stream.subscribe(f"{user_id}:{instrument_id}", websocket)
        await candle_stream.subscribe(f"user:{user_id}", websocket)

    from app.market_data.candle_aggregator import candle_aggregator
    live_state = candle_aggregator.get_live_state(instrument_id)
    await websocket.send_json({
        "type": "connected",
        "instrument_id": instrument_id,
        "state": live_state,
    })

    try:
        while True:
            message = await websocket.receive_text()
            if message == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    finally:
        await candle_stream.unsubscribe(instrument_id, websocket)
        if user_id:
            await candle_stream.unsubscribe(f"{user_id}:{instrument_id}", websocket)
            await candle_stream.unsubscribe(f"user:{user_id}", websocket)
