"""
Paper Execution Bridge for 3-Candle Breakout Strategy.

Strictly isolated simulation engine that executes virtual BUY/SELL orders based on
real-time Angel One SmartAPI live market data and 3-candle strategy triggers.

Guarantees:
  1. NEVER calls any broker order placement endpoint.
  2. Executes trades using virtual capital only.
  3. Uses underlying NIFTY chart price for strategy breakout triggers, but executes
     the paper order at the selected option contract's live premium (ask/bid/LTP) of the signal tick.
  4. Preserves open positions if market feed disconnects.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import select

from app.audit.service import record_event
from app.broker.registry import multi_broker_registry
from app.db import SessionLocal
from app.execution.models import PaperPositionRecord
from app.execution.schemas import PaperFillRequest, PaperOrderRequest
from app.execution.service import (
    PaperExecutionError,
    apply_paper_fill,
    place_paper_order,
)
from app.market_data.angel_one_feed import LiveTick
from app.options.service import get_selected_contract
from app.portfolio.service import portfolio_summary
from app.risk.service import read_risk_settings
from app.risk.engine import daily_loss_limit_hit, square_off_due
from app.strategy.models import StrategySetupRecord
from app.strategy.three_candle_engine import (
    ThreeCandleSetup,
    ThreeCandleState,
    ThreeCandleStrategyEngine,
)
from app.strategy.three_candle_service import persist_strategy_setup

logger = logging.getLogger(__name__)

_EXECUTION_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_EXECUTION_LOCKS_GUARD = threading.Lock()
_RISK_SETTINGS_CACHE: dict[str, tuple[float, Any, Decimal]] = {}
_RISK_CACHE_TTL_SECONDS = 2.0

# Live-feed signals execute here, off the WebSocket thread: a BUY/SELL never waits behind database
# I/O, and the feed keeps processing every tick (other strike's SL/target) while an order is placed.
_SIGNAL_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="signal-exec")
_RISK_REFRESH_INFLIGHT: set[str] = set()
_RISK_REFRESH_GUARD = threading.Lock()


def _background_supported() -> bool:
    """Worker threads need a real connection pool; an in-memory SQLite (tests) runs inline."""
    try:
        bind = getattr(SessionLocal, "kw", {}).get("bind")
        return bind is None or bind.dialect.name != "sqlite"
    except Exception:
        return False


def _refresh_risk_cache(user_id: str) -> None:
    """Reload risk settings + daily P&L for the in-memory guardrail check (runs off the feed thread)."""
    try:
        with SessionLocal() as session:
            session.info["user_id"] = user_id
            from app.risk.guard import daily_pnl, user_is_live

            risk_settings = read_risk_settings(session)
            pnl = daily_pnl(session, user_id, user_is_live(user_id, session))  # real day P&L (reset ignored)
            # Unknown demat P&L is cached as 0 here; the full guardrail check re-reads it.
            _RISK_SETTINGS_CACHE[user_id] = (time.monotonic(), risk_settings, pnl if pnl is not None else Decimal("0"))
    except Exception as exc:
        logger.warning("Risk cache refresh failed for %s: %s", user_id, exc)
    finally:
        with _RISK_REFRESH_GUARD:
            _RISK_REFRESH_INFLIGHT.discard(user_id)


def _schedule_risk_refresh(user_id: str) -> None:
    with _RISK_REFRESH_GUARD:
        if user_id in _RISK_REFRESH_INFLIGHT:
            return
        _RISK_REFRESH_INFLIGHT.add(user_id)
    try:
        _SIGNAL_EXECUTOR.submit(_refresh_risk_cache, user_id)
    except Exception:
        with _RISK_REFRESH_GUARD:
            _RISK_REFRESH_INFLIGHT.discard(user_id)


def _get_exec_lock(user_id: Optional[str], side: Optional[str]) -> threading.Lock:
    key = (user_id or "__default__", (side or "DEFAULT").upper())
    with _EXECUTION_LOCKS_GUARD:
        lock = _EXECUTION_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _EXECUTION_LOCKS[key] = lock
        return lock


def _invalidate_risk_cache(user_id: Optional[str]) -> None:
    if user_id:
        _RISK_SETTINGS_CACHE.pop(user_id, None)


def _strategy_level_price(setup: Any, exit_reason: Optional[str] = None) -> Optional[Decimal]:
    """PAPER fill at the strategy's own level (zero slippage), or None when there is no such level.

    Entry (Candle 3 breakout): the breakout trigger, C2 high.
    Exit on stop loss: the SL level (C2 low). Exit on target: the target level.
    Other exits (square-off, daily max loss, emergency, manual) keep the live rate.
    """
    if exit_reason is None:
        level = getattr(setup, "entry_trigger_level", None)
    elif exit_reason == "STOP_LOSS":
        level = getattr(setup, "stop_loss_level", None)
    elif exit_reason == "TARGET":
        level = getattr(setup, "target_level", None)
    else:
        return None
    if level is None:
        return None
    level = Decimal(str(level))
    return level if level > 0 else None


# A stop loss is filled at exactly the SL level, unless the price JUMPS through it: when the tick
# that breaks the SL is more than this far below it (1% of the SL, at least ₹0.50), the market
# gapped and a real stop would fill near that tick, so the paper SELL fills at the tick price.
SL_GAP_PCT = Decimal("0.01")
SL_GAP_MIN = Decimal("0.50")


def _paper_sl_fill(sl_level: Decimal, tick: Optional[LiveTick]) -> Decimal:
    px = getattr(tick, "last_traded_price", None) if tick is not None else None
    if px is None or Decimal(str(px)) <= 0:
        return sl_level
    px = Decimal(str(px))
    gap = max(SL_GAP_MIN, (sl_level * SL_GAP_PCT))
    return px if px < sl_level - gap else sl_level


def resolve_live_option_price(
    symbol: str,
    user_id: Optional[str] = None,
    setup_premium: Optional[Decimal] = None,
    tick: Optional[LiveTick] = None,
    is_exit: bool = False,
    db: Any = None,
) -> tuple[Optional[Decimal], bool]:
    """
    Resolve the exact live option premium rate for the selected strike contract (`symbol`).
    Returns `(price, is_live_broker_connected)`. Never prefers hardcoded constants when
    live market ticks, aggregator LTP, feed cache, Angel One REST quotes, or candles exist.
    """
    if tick and tick.token != "26000":
        quote_px = tick.best_bid if is_exit else tick.best_ask
        if quote_px is not None and quote_px > 0:
            return Decimal(str(quote_px)), True
        if tick.last_traded_price is not None and tick.last_traded_price > 0:
            return Decimal(str(tick.last_traded_price)), True

    if setup_premium is not None and setup_premium > 0:
        return Decimal(str(setup_premium)), False

    agg_ltp: Optional[Decimal] = None
    agg_at: Optional[datetime] = None
    try:
        from app.market_data.candle_aggregator import candle_aggregator

        agg_val = candle_aggregator._last_ltp.get(symbol)
        if agg_val is not None and agg_val > 0:
            agg_ltp = Decimal(agg_val)
            agg_at = candle_aggregator._last_tick_time.get(symbol)
    except Exception:
        pass

    tok: Optional[str] = None
    feed_ltp: Optional[Decimal] = None
    feed_at: Optional[datetime] = None
    try:
        from app.market_data.angel_one_feed import angel_one_feed
        from app.options.live_market_service import live_option_service

        # Only this contract's own tick, timed by its own arrival (the feed-wide last_tick_at is
        # whichever token ticked last, usually the NIFTY index, and says nothing about this price).
        inst = live_option_service.get_instrument_by_symbol(symbol)
        if inst and inst.get("token"):
            tok = str(inst["token"])
            tok_ltp = angel_one_feed.last_ltp.get(tok)
            if tok_ltp is not None and tok_ltp > 0:
                feed_ltp = Decimal(tok_ltp)
                feed_at = getattr(angel_one_feed, "last_tick_at_by_token", {}).get(tok)
    except Exception:
        pass

    if agg_ltp is not None and feed_ltp is not None:
        if agg_at is not None and (feed_at is None or agg_at >= feed_at):
            return agg_ltp, False
        return feed_ltp, False
    if feed_ltp is not None:
        return feed_ltp, False
    if agg_ltp is not None:
        return agg_ltp, False

    is_live_broker = False
    if user_id and tok:
        try:
            from app.broker.base import BrokerType
            from app.broker.registry import get_user_broker_registry
            from app.market_data.angel_one_feed import angel_one_feed

            reg = get_user_broker_registry(user_id, db=db)
            adapter = reg.get_adapter(BrokerType.ANGEL_ONE)
            is_live_broker = bool(
                getattr(adapter, "_connected", False)
                and (getattr(adapter, "_live_authenticated", False) or not getattr(adapter, "_sandbox", True))
            )
            if is_live_broker:
                q = adapter.fetch_quote(mode="LTP", exchange="NFO", token=tok)
                fetched = (q.get("data") or {}).get("fetched") or []
                if fetched and fetched[0].get("ltp"):
                    live_px = Decimal(str(fetched[0]["ltp"]))
                    if live_px > 0:
                        angel_one_feed.last_ltp[tok] = live_px
                        angel_one_feed.last_ltp[symbol] = live_px
                        getattr(angel_one_feed, "last_tick_at_by_token", {})[tok] = datetime.now(timezone.utc)
                        return live_px, True
        except Exception as exc:
            logger.debug("Live quote lookup failed for %s (%s): %s", symbol, tok, exc)

    if db is not None:
        try:
            from app.market_data.models import CandleRecord

            latest = db.scalar(
                select(CandleRecord)
                .where(
                    CandleRecord.instrument_id == symbol,
                    CandleRecord.timeframe_minutes.in_([1, 5]),
                )
                .order_by(CandleRecord.timestamp.desc())
                .limit(1)
            )
            if latest is not None and Decimal(latest.close) > 0:
                return Decimal(latest.close), is_live_broker
        except Exception:
            pass

    return None, is_live_broker


def is_paper_trading_mode(user_id: Optional[str] = None) -> bool:
    """Returns True if the system is operating in simulated paper trading mode for the user."""
    # Live trading must be explicitly enabled via multi-broker settings.
    # By default, paper trading is active and live broker orders are strictly forbidden.
    from app.broker.registry import get_user_broker_registry
    registry = get_user_broker_registry(user_id)
    return not registry.is_live_trading_enabled()


def handle_strategy_signals(
    engine: ThreeCandleStrategyEngine,
    tick: Optional[LiveTick] = None,
    user_id: Optional[str] = None,
    db: Optional[SessionLocal] = None,
    side: Optional[str] = None,
    lots: int = 1,
    background: bool = False,
) -> None:
    """
    Evaluates current 3-candle engine state and executes corresponding orders
    in either PAPER mode (virtual funds) or LIVE mode (real broker API)
    in fractions of a second without stalling unchanged ticks on DB I/O.
    Enforces risk guardrails: 15:15 IST square-off, daily max loss, emergency stop.

    background=True (live feed): the order runs on a worker thread at the signal tick's rate,
    so the feed never blocks on database or broker I/O.
    """
    setup = engine.setup
    background = background and db is None and _background_supported()

    # LIVE: a valid setup gets its stop-limit BUY resting at C2 high (placed by the reconciler).
    if setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT and side:
        from app.execution import live_resting

        live_resting.wake()

    # Guard: If data feed is not valid, block new entries but preserve existing positions
    if not setup.data_feed_valid and not setup.has_active_position:
        return

    entry_signal = (setup.state == ThreeCandleState.ENTRY_TRIGGERED and not setup.has_active_position)
    exit_signal = (
        setup.state in (ThreeCandleState.STOP_LOSS_TRIGGERED, ThreeCandleState.TARGET_TRIGGERED)
        and setup.has_active_position
    )

    # Zero-DB fast path for non-signal ticks when db session is not explicitly supplied
    if db is None and not entry_signal and not exit_signal:
        if not setup.has_active_position:
            return
        # Fast in-memory check for intraday square-off or cached risk breaches
        target_uid = user_id or getattr(setup, "user_id", None)
        cached = _RISK_SETTINGS_CACHE.get(target_uid) if target_uid else None
        if cached is not None:
            cached_at, cached_risk, cached_daily_pnl = cached
            now_mono = time.monotonic()
            fresh = (now_mono - cached_at) < _RISK_CACHE_TTL_SECONDS
            from app.risk.guard import square_off_time_for, user_is_live

            needs_guardrail_exit = (
                cached_risk.emergency_stop
                or square_off_due(datetime.now(timezone.utc), square_off_time_for(cached_risk, user_is_live(target_uid)))
                or daily_loss_limit_hit(cached_daily_pnl, cached_risk)
            )
            if not needs_guardrail_exit:
                if fresh:
                    return
                if background and target_uid:
                    # Re-check against the last known values now; reload them off the feed thread.
                    _schedule_risk_refresh(target_uid)
                    return
        elif background and target_uid:
            _schedule_risk_refresh(target_uid)
            return

    exec_lock = _get_exec_lock(user_id or getattr(setup, "user_id", None), side)

    def _execute(session):
        target_uid = user_id or getattr(setup, "user_id", None)
        if target_uid:
            session.info["user_id"] = target_uid
        if not session.info.get("user_id"):
            logger.debug("Strategy execution skipped: No user_id associated with execution context.")
            return

        is_paper = is_paper_trading_mode(session.info.get("user_id"))

        # 1. Check Breakout Entry Signal
        if setup.state == ThreeCandleState.ENTRY_TRIGGERED and not setup.has_active_position:
            if setup.has_active_position:
                _check_risk_guardrails_and_square_off(session, engine, is_paper, tick=tick)
            if is_paper:
                _execute_paper_entry(session, engine, tick, side=side, lots=lots)
            else:
                _execute_live_entry(session, engine, tick, side=side, lots=lots)

        # 2. Check Stop Loss or Target Signal IMMEDIATELY (prioritize strategy SL/Target exit reason)
        elif setup.state in (ThreeCandleState.STOP_LOSS_TRIGGERED, ThreeCandleState.TARGET_TRIGGERED) and setup.has_active_position:
            exit_reason_label = "STOP_LOSS" if setup.state == ThreeCandleState.STOP_LOSS_TRIGGERED else "TARGET"
            if is_paper:
                _execute_paper_exit(session, engine, tick, exit_reason=exit_reason_label)
            else:
                _execute_live_exit(session, engine, tick, exit_reason=exit_reason_label, side=side)

        # 3. Check Risk Guardrails (Emergency Stop, 15:15 IST Square-off, Daily Max Loss) while position is open
        elif setup.has_active_position:
            _check_risk_guardrails_and_square_off(session, engine, is_paper, tick=tick, side=side)

    def _run_with_own_session() -> None:
        try:
            with SessionLocal() as session:
                try:
                    _execute(session)
                except Exception as exc:
                    logger.exception("Error in strategy execution bridge: %s", exc)
        finally:
            exec_lock.release()

    acquired = exec_lock.acquire(blocking=False)
    if not acquired:
        # The side is busy (e.g. a BUY confirmation is placing the target order). An entry tick can
        # wait for the next tick, but an SL / target / guardrail exit must not be lost: queue it.
        if exit_signal or setup.has_active_position:
            _queue_exit_retry(exec_lock, user_id or getattr(setup, "user_id", None), side, _execute)
        return

    if db is None and background:
        try:
            _SIGNAL_EXECUTOR.submit(_run_with_own_session)
        except Exception:
            exec_lock.release()
            raise
        return

    if db is None:
        _run_with_own_session()
        return
    try:
        try:
            _execute(db)
        except Exception as exc:
            logger.exception("Error in strategy execution bridge: %s", exc)
    finally:
        exec_lock.release()


_EXIT_RETRY_PENDING: set[tuple[Optional[str], Optional[str]]] = set()
_EXIT_RETRY_GUARD = threading.Lock()
_EXIT_RETRY_LOCK_TIMEOUT = 15.0


def _queue_exit_retry(exec_lock: threading.Lock, user_id: Optional[str], side: Optional[str], execute) -> None:
    """Run the exit check as soon as the side lock frees up (one queued retry per side)."""
    key = (user_id, side)
    with _EXIT_RETRY_GUARD:
        if key in _EXIT_RETRY_PENDING:
            return
        _EXIT_RETRY_PENDING.add(key)

    def _deferred() -> None:
        try:
            if not exec_lock.acquire(timeout=_EXIT_RETRY_LOCK_TIMEOUT):
                logger.error("Exit retry for %s %s: side still busy after %ss", user_id, side, _EXIT_RETRY_LOCK_TIMEOUT)
                return
            try:
                with SessionLocal() as session:
                    execute(session)  # re-reads the engine state: does nothing if already handled
            except Exception as exc:
                logger.exception("Queued exit retry failed: %s", exc)
            finally:
                exec_lock.release()
        finally:
            with _EXIT_RETRY_GUARD:
                _EXIT_RETRY_PENDING.discard(key)

    if _background_supported():
        try:
            _SIGNAL_EXECUTOR.submit(_deferred)
            return
        except Exception:
            pass
    _deferred()


def _check_risk_guardrails_and_square_off(
    db: SessionLocal,
    engine: ThreeCandleStrategyEngine,
    is_paper: bool = True,
    tick: Optional[LiveTick] = None,
    side: Optional[str] = None,
) -> None:
    """Checks risk rules and executes immediate exit if limits or intraday square-off time is reached."""
    if not engine.setup.has_active_position:
        return

    from app.risk.guard import daily_pnl, square_off_time_for

    uid = db.info.get("user_id") if hasattr(db, "info") else None
    risk_settings = read_risk_settings(db)
    now_utc = datetime.now(timezone.utc)

    # 1 & 2. Emergency stop / intraday square-off time: stop the whole algo and square off
    # EVERY open position (all strikes) at live rates via the central square-off routine.
    reason = None
    if risk_settings.emergency_stop:
        reason = "EMERGENCY_STOP"
    elif square_off_due(now_utc, square_off_time_for(risk_settings, not is_paper)):
        reason = "INTRADAY_SQUARE_OFF"
    if reason is not None:
        engine.setup.data_feed_valid = False
        _trigger_full_square_off(uid, reason)
        return

    # 3. Maximum daily loss (LIVE: the demat's own P&L; PAPER: the paper ledger)
    pnl = daily_pnl(db, uid, not is_paper)
    if uid:
        _RISK_SETTINGS_CACHE[uid] = (time.monotonic(), risk_settings, pnl if pnl is not None else Decimal("0"))
    if pnl is not None and daily_loss_limit_hit(pnl, risk_settings):
        logger.warning("Daily maximum loss limit hit (%s). Square-off open position.", pnl)
        if is_paper:
            _execute_paper_exit(db, engine, tick, exit_reason="DAILY_MAX_LOSS")
        else:
            _execute_live_exit(db, engine, tick, exit_reason="DAILY_MAX_LOSS", side=side)
        return


_PENDING_FULL_SQUARE_OFF: set[str] = set()
_PENDING_FULL_SQUARE_OFF_GUARD = threading.Lock()


def _trigger_full_square_off(user_id: Optional[str], reason: str) -> None:
    """
    Run the full square-off on a background thread. The caller holds this side's execution
    lock, and the square-off needs every side's lock, so it must not run inline here.
    """
    key = user_id or "__default__"
    with _PENDING_FULL_SQUARE_OFF_GUARD:
        if key in _PENDING_FULL_SQUARE_OFF:
            return
        _PENDING_FULL_SQUARE_OFF.add(key)

    def _run() -> None:
        from app.risk.square_off import square_off_all_and_stop_algo

        try:
            with SessionLocal() as session:
                if user_id:
                    session.info["user_id"] = user_id
                square_off_all_and_stop_algo(session, user_id, reason)
        except Exception:
            logger.exception("Full square-off (%s) failed for user %s", reason, user_id)
        finally:
            with _PENDING_FULL_SQUARE_OFF_GUARD:
                _PENDING_FULL_SQUARE_OFF.discard(key)

    threading.Thread(target=_run, name=f"square-off-{reason}-{key}", daemon=True).start()


def paper_lot_size(symbol: str) -> int:
    """Exchange lot size of an option contract (Angel One scrip master), 65 if unknown."""
    try:
        from app.options.live_market_service import live_option_service

        inst = live_option_service.get_instrument_by_symbol(symbol)
        size = int(float((inst or {}).get("lotsize") or 0))
        if size > 0:
            return size
    except Exception:
        pass
    return 65


def _execute_paper_entry(
    db: SessionLocal,
    engine: ThreeCandleStrategyEngine,
    tick: Optional[LiveTick],
    side: Optional[str] = None,
    lots: int = 1,
) -> None:
    """Simulates immediate market BUY order fill for the NIFTY CE or PE option."""
    setup = engine.setup
    option_side = (side or ("PE" if (setup.selected_contract_id or "").upper().endswith("PE") else "CE")).upper()
    strategy_tag = f"THREE_CANDLE_{option_side}" if side else "THREE_CANDLE"

    target_symbol: Optional[str] = setup.selected_contract_id
    lot_size = 65

    # Prefer bound contract symbol (especially when running concurrent CE & PE engines)
    if target_symbol:
        from app.options.models import OptionContractRecord
        if db.get(OptionContractRecord, target_symbol) is None:
            target_symbol = None

    selected = get_selected_contract(db) if target_symbol is None else None
    if target_symbol is None and selected is not None:
        _selection, _snapshot, selected_contract, lot_meta = selected
        target_symbol = selected_contract.instrument_identifier
    # The selection snapshot stores the TOTAL quantity (lots x lot size); `lots` is applied
    # below, so the per-lot size must be the exchange lot size, not the snapshot value.
    if target_symbol is not None:
        lot_size = paper_lot_size(target_symbol)

    if target_symbol is None:
        try:
            from app.options.service import build_simulated_master, select_contract, get_nifty_market_expiries
            from app.options.schemas import SimulatedMasterRequest
            expiries = get_nifty_market_expiries()
            exp_date = expiries[0]["date"]
            spot_val = setup.last_tick_price or Decimal("25850.00")
            req = SimulatedMasterRequest(
                reference_spot=spot_val,
                strike_step=Decimal("50"),
                lot_size=65,
                expiry=exp_date,
                option_type=option_side,
            )
            snapshot_id, _contracts, _snapshot, entries = build_simulated_master(db, req)
            atm_entry = next(e for e in entries if e.is_atm)
            if not side:
                select_contract(db, snapshot_id, atm_entry.instrument_identifier)
            target_symbol = atm_entry.instrument_identifier
        except Exception as sel_err:
            logger.warning("Could not auto-select option contract: %s", sel_err)

    if target_symbol is None:
        setup.status_message = "Paper entry blocked: No option contract selected"
        logger.warning(setup.status_message)
        return

    quantity = max(1, int(lots)) * lot_size

    # Determine option entry rate strictly from selected strike's live market data
    uid = getattr(setup, "user_id", None) or (db.info.get("user_id") if hasattr(db, "info") else None)
    fill_price, is_live_broker = resolve_live_option_price(
        target_symbol,
        user_id=uid,
        setup_premium=setup.option_live_premium,
        tick=tick,
        is_exit=False,
        db=db,
    )

    if fill_price is None or fill_price <= 0:
        # Paper fills only at the selected strike's live rate; never at a made-up price.
        setup.status_message = f"Paper entry waiting: live rate unavailable for {target_symbol}"
        logger.warning(setup.status_message)
        persist_strategy_setup(db, setup)
        return

    # Zero slippage: a strategy breakout fills at exactly the breakout level (C2 high), not at the
    # first sampled tick above it or the ask. Without a level (e.g. no setup) the live rate is used.
    level_price = _strategy_level_price(setup) if setup.state == ThreeCandleState.ENTRY_TRIGGERED else None
    simulated_fill_price = (level_price or fill_price).quantize(Decimal("0.0001"))

    # Check available virtual funds
    summary = portfolio_summary(db)
    avail_capital = summary.available_capital
    required_funds = (simulated_fill_price * Decimal(quantity)).quantize(Decimal("0.01"))

    if avail_capital is not None and required_funds > avail_capital:
        reason = f"Insufficient available capital: Required ₹{required_funds} exceeds available ₹{avail_capital}"
        setup.status_message = f"Order invalid ({reason})"
        setup.invalidation_reason = reason
        setup.state = ThreeCandleState.INVALIDATED
        logger.warning("PAPER BUY REJECTED (%s): %s", target_symbol, reason)
        from app.execution.models import PaperOrderRecord
        rejected_order = PaperOrderRecord(
            order_id=f"PAPER-REJ-{uuid.uuid4().hex[:14].upper()}",
            client_order_id=f"PAPER-REJ-{setup.setup_id[:8]}-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}",
            instrument_identifier=target_symbol,
            side="BUY",
            requested_quantity=quantity,
            filled_quantity=0,
            average_fill_price=None,
            reference_price=simulated_fill_price,
            status="REJECTED",
            rejection_reason=reason[:240],
            order_type="MARKET",
            trigger_price=setup.last_tick_price or setup.entry_trigger_level,
            strategy_id=strategy_tag,
            broker_reference="PAPER_MODE",
        )
        db.add(rejected_order)
        record_event(
            db,
            category="paper_execution",
            event="order_rejected",
            severity="WARNING",
            message=reason,
            instrument_identifier=target_symbol,
            details={"order_id": rejected_order.order_id, "required_funds": str(required_funds), "available_capital": str(avail_capital)},
        )
        persist_strategy_setup(db, setup)
        return

    client_order_id = f"PAPER-BUY-{setup.setup_id[:8]}-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
    trigger_nifty_price = setup.last_tick_price or setup.entry_trigger_level

    order_req = PaperOrderRequest(
        client_order_id=client_order_id,
        instrument_identifier=target_symbol,
        side="BUY",
        quantity=quantity,
        reference_price=simulated_fill_price,
        order_type="MARKET",
        trigger_price=trigger_nifty_price,
        strategy_id=strategy_tag,
        broker_reference="PAPER_MODE",
    )
    order = place_paper_order(db, order_req)

    if order.status == "PENDING":
        fill_req = PaperFillRequest(
            client_fill_id=f"FILL-BUY-{order.order_id}",
            quantity=quantity,
            price=simulated_fill_price,
        )
        order = apply_paper_fill(db, order.order_id, fill_req)

    if order.status == "REJECTED":
        reason = order.rejection_reason or "rejected"
        setup.status_message = f"Order rejected ({target_symbol}): {reason}"
        setup.invalidation_reason = reason
        setup.state = ThreeCandleState.INVALIDATED
        logger.warning("PAPER BUY REJECTED for %s: %s", target_symbol, reason)
        persist_strategy_setup(db, setup)
        return

    # Align PaperPositionRecord SL & Target with strategy setup levels when set
    if setup.stop_loss_level is not None or setup.target_level is not None:
        pos_rec = db.scalar(
            select(PaperPositionRecord)
            .where(
                PaperPositionRecord.status == "OPEN",
                PaperPositionRecord.instrument_identifier == target_symbol,
            )
            .limit(1)
        )
        if pos_rec is not None:
            if setup.stop_loss_level is not None:
                pos_rec.stop_loss_price = setup.stop_loss_level
            if setup.target_level is not None:
                pos_rec.target_price = setup.target_level
            db.commit()

    _invalidate_risk_cache(db.info.get("user_id") if hasattr(db, "info") else None)
    setup.selected_contract_id = target_symbol
    engine.record_entry_order_submitted(order.order_id)
    engine.record_entry_fill(simulated_fill_price, quantity)
    persist_strategy_setup(db, setup)

    logger.info(
        "PAPER BUY FILLED (%s): %s @ ₹%s (Qty: %s). SL=%s Target=%s",
        option_side,
        target_symbol,
        simulated_fill_price,
        quantity,
        setup.stop_loss_level,
        setup.target_level,
    )


def _execute_paper_exit(
    db: SessionLocal,
    engine: ThreeCandleStrategyEngine,
    tick: Optional[LiveTick],
    exit_reason: str = "MANUAL_EXIT",
) -> None:
    """Simulates immediate market SELL order fill to square off ONLY this setup's active position."""
    setup = engine.setup

    stmt = select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN")
    if setup.selected_contract_id:
        stmt = stmt.where(PaperPositionRecord.instrument_identifier == setup.selected_contract_id)
    position = db.scalar(stmt.order_by(PaperPositionRecord.opened_at.desc()).limit(1).with_for_update())
    if position is None:
        logger.warning("No open paper position found to exit for setup %s (%s)", setup.setup_id, setup.selected_contract_id)
        setup.has_active_position = False
        setup.state = ThreeCandleState.POSITION_CLOSED
        persist_strategy_setup(db, setup)
        return

    uid = getattr(setup, "user_id", None) or (db.info.get("user_id") if hasattr(db, "info") else None)
    exit_price, _ = resolve_live_option_price(
        position.instrument_identifier,
        user_id=uid,
        setup_premium=setup.option_live_premium,
        tick=tick,
        is_exit=True,
        db=db,
    )

    if exit_price is None or exit_price <= 0:
        exit_price = position.average_entry_price

    # Zero slippage: a stop loss exits at exactly the SL level and a target at exactly the target
    # level. Square-off, daily max loss and manual exits keep the live rate of the moment.
    level_price = _strategy_level_price(setup, exit_reason)
    if level_price is not None and exit_reason == "STOP_LOSS":
        level_price = _paper_sl_fill(level_price, tick)  # a real gap below the SL fills at the gap price
    simulated_exit_price = max(Decimal("0.05"), level_price or exit_price).quantize(Decimal("0.0001"))

    client_order_id = f"PAPER-SELL-{exit_reason}-{setup.setup_id[:8]}-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
    trigger_nifty_price = setup.last_tick_price
    option_side = "PE" if position.instrument_identifier.upper().endswith("PE") else "CE"

    order_req = PaperOrderRequest(
        client_order_id=client_order_id,
        instrument_identifier=position.instrument_identifier,
        side="SELL",
        quantity=position.quantity,
        reference_price=simulated_exit_price,
        order_type="MARKET",
        trigger_price=trigger_nifty_price,
        strategy_id=f"THREE_CANDLE_{option_side}",
        broker_reference="PAPER_MODE",
        exit_reason=exit_reason,
    )
    order = place_paper_order(db, order_req)

    if order.status in ("PENDING", "PARTIALLY_FILLED"):
        fill_req = PaperFillRequest(
            client_fill_id=f"FILL-SELL-{order.order_id}",
            quantity=position.quantity,
            price=simulated_exit_price,
        )
        order = apply_paper_fill(db, order.order_id, fill_req)

    if order.status == "REJECTED":
        setup.status_message = f"Paper SELL exit rejected: {order.rejection_reason or 'rejected'}"
        logger.warning("PAPER SELL REJECTED for %s: %s", position.instrument_identifier, order.rejection_reason)
        persist_strategy_setup(db, setup)
        return

    _invalidate_risk_cache(db.info.get("user_id") if hasattr(db, "info") else None)
    engine.record_exit_order_submitted(order.order_id)
    engine.record_exit_fill(simulated_exit_price)
    persist_strategy_setup(db, setup)

    logger.info(
        "PAPER SELL FILLED (%s): %s @ ₹%s (Qty: %s). Trigger: %s",
        exit_reason,
        position.instrument_identifier,
        simulated_exit_price,
        position.quantity,
        trigger_nifty_price,
    )


# ---------------------------------------------------------------------------
# LIVE execution (real Angel One orders -> demat)
#
# Rules:
#  * Entry BUY / exit SELL are real MARKET orders on the bound CE/PE strike (NFO, INTRADAY).
#  * An order is only treated as filled after the broker's order book says so; the fill
#    is confirmed on a background thread so ticks for the other side are never stalled.
#  * An exit always sells the quantity actually held in the demat (getPosition netqty),
#    capped at the algo's own entry quantity, so it can never create a short position.
#  * A rejected / unfilled exit keeps the position monitored and is retried.
# ---------------------------------------------------------------------------

_LIVE_CONFIRM_TIMEOUT_SECONDS = 8.0
_UNKNOWN_RECHECKS = 3
_UNKNOWN_RECHECK_SECONDS = 2.0
_LIVE_EXIT_RETRY_SECONDS = 2.0
_LIVE_EXIT_LAST_ATTEMPT: dict[int, float] = {}


def _side_of(symbol: Optional[str], side: Optional[str] = None) -> str:
    if side:
        return side.upper()
    return "PE" if (symbol or "").strip().upper().endswith("PE") else "CE"


def _live_binding(user_id: Optional[str], symbol: Optional[str], side: Optional[str]) -> dict[str, Any]:
    """Bound strike metadata (token, lots, lot_size) for this side if it matches `symbol`."""
    if not user_id:
        return {}
    try:
        from app.strategy.user_strategy_registry import get_user_dual_bindings

        meta = dict(get_user_dual_bindings(user_id).get(_side_of(symbol, side), {}) or {})
    except Exception:
        return {}
    if symbol and meta.get("symbol") and str(meta["symbol"]) != str(symbol):
        return {"lots": meta.get("lots"), "lot_size": meta.get("lot_size")}
    return meta


def _symbol_token(symbol: str, binding: dict[str, Any]) -> Optional[str]:
    tok = binding.get("token")
    if tok and str(tok) not in ("SIM_OPT", "None"):
        return str(tok)
    try:
        from app.options.live_market_service import live_option_service

        inst = live_option_service.get_instrument_by_symbol(symbol)
        if inst and inst.get("token"):
            return str(inst["token"])
    except Exception:
        pass
    return None


def _routed_adapter(broker_reg: Any) -> Any:
    try:
        return broker_reg.get_adapter(broker_reg.selected_broker)
    except Exception:
        return None


def _final_order_state(adapter: Any, order_id: str, variety: str = "NORMAL") -> Any:
    """Wait for the broker to finalise the order; cancel it if it is still open after the timeout."""
    from app.broker.base import OrderStatus

    if adapter is None or not hasattr(adapter, "wait_for_order_final"):
        return None
    final = adapter.wait_for_order_final(order_id, timeout_seconds=_LIVE_CONFIRM_TIMEOUT_SECONDS)
    if final is not None and final.order_status in (OrderStatus.SUBMITTED, OrderStatus.PENDING, OrderStatus.PARTIALLY_FILLED):
        logger.warning("Live order %s still open after %ss; cancelling remainder.", order_id, _LIVE_CONFIRM_TIMEOUT_SECONDS)
        if hasattr(adapter, "cancel_live_order"):
            try:
                adapter.cancel_live_order(order_id, variety=variety)
            except TypeError:
                adapter.cancel_live_order(order_id)
        final = adapter.wait_for_order_final(order_id, timeout_seconds=3.0) or final
    return final


def _broker_net_qty(adapter: Any, symbol: str) -> Optional[int]:
    if adapter is None or not hasattr(adapter, "fetch_net_quantity"):
        return None
    try:
        return adapter.fetch_net_quantity(symbol, "NFO")
    except Exception as exc:
        logger.warning("Could not read demat net quantity for %s: %s", symbol, exc)
        return None


def _run_with_side_lock(user_id: Optional[str], side: Optional[str], fn) -> None:
    lock = _get_exec_lock(user_id, side)
    got = lock.acquire(timeout=15.0)
    try:
        with SessionLocal() as session:
            if user_id:
                session.info["user_id"] = user_id
            fn(session)
    except Exception:
        logger.exception("Live order confirmation failed")
    finally:
        if got:
            lock.release()


def _start_background(name: str, target) -> None:
    threading.Thread(target=target, name=name, daemon=True).start()


def _execute_live_entry(
    db: SessionLocal,
    engine: ThreeCandleStrategyEngine,
    tick: Optional[LiveTick],
    side: Optional[str] = None,
    lots: int = 1,
) -> None:
    """Places a real MARKET BUY for the bound strike and confirms the fill from the broker order book."""
    from app.broker.base import BrokerOrderRequest, OrderProduct, OrderSide, OrderStatus, OrderType
    from app.broker.registry import get_user_broker_registry

    setup = engine.setup
    uid = getattr(setup, "user_id", None) or (db.info.get("user_id") if hasattr(db, "info") else None)

    # No new LIVE risk after daily max loss (demat P&L), at / after square-off time, or in emergency.
    from app.risk.guard import new_entry_block_reason

    block = new_entry_block_reason(db, uid)
    if block:
        from app.execution import live_resting

        resting = live_resting.take_entry(uid, _side_of(setup.selected_contract_id, side), setup.setup_id) if uid else None
        if resting is not None:
            broker_reg = get_user_broker_registry(uid, db=db)
            live_resting._cancel_entry(uid, resting.side, resting, broker_reg, _routed_adapter(broker_reg), block)
        setup.state = ThreeCandleState.INVALIDATED
        setup.invalidation_reason = block
        setup.status_message = f"Live entry blocked: {block}"
        record_event(db, category="live_execution", event="live_entry_blocked", severity="WARNING",
                     message=setup.status_message, instrument_identifier=setup.selected_contract_id)
        persist_strategy_setup(db, setup)
        logger.warning(setup.status_message)
        return
    # The bound CE/PE strike needs no database lookup: the BUY goes out without waiting on I/O.
    target_symbol = setup.selected_contract_id
    selected = None
    if target_symbol is None:
        selected = get_selected_contract(db)
        target_symbol = selected[2].instrument_identifier if selected else None
    if target_symbol is None:
        setup.status_message = "Live entry blocked: No option contract selected"
        logger.warning(setup.status_message)
        return

    option_side = _side_of(target_symbol, side)
    binding = _live_binding(uid, target_symbol, option_side)
    if selected is None and not binding.get("lot_size"):
        selected = get_selected_contract(db)
    lot_meta = selected[3] if (selected and selected[2].instrument_identifier == target_symbol) else None
    lot_size = int(binding.get("lot_size") or (lot_meta.lot_size if lot_meta else 65))
    quantity = max(1, int(lots)) * lot_size

    ref_price, is_live_broker = resolve_live_option_price(
        target_symbol, user_id=uid, setup_premium=setup.option_live_premium, tick=tick, is_exit=False, db=db,
    )
    if ref_price is None or ref_price <= 0:
        setup.status_message = f"Live entry blocked: Live rate unavailable for {target_symbol}"
        setup.invalidation_reason = setup.status_message
        setup.state = ThreeCandleState.INVALIDATED
        logger.warning(setup.status_message)
        persist_strategy_setup(db, setup)
        return

    from app.execution import live_resting

    # Exact price: the stop-limit BUY already resting at C2 high takes this breakout. Without one,
    # a LIMIT BUY at C2 high (never above it); it is cancelled if it does not fill in time.
    resting = live_resting.take_entry(uid, option_side, setup.setup_id) if uid else None
    cancel_variety = "NORMAL"
    limit_price = live_resting.tick_down(setup.entry_trigger_level) if setup.entry_trigger_level else None
    req = BrokerOrderRequest(
        trading_symbol=target_symbol,
        symbol_token=_symbol_token(target_symbol, binding),
        exchange="NFO",
        side=OrderSide.BUY,
        quantity=quantity,
        price=limit_price or ref_price,
        order_type=OrderType.LIMIT if limit_price else OrderType.MARKET,
        product_type=OrderProduct.MIS,
        client_order_id=f"ALGO{option_side}{setup.setup_id[:8]}",
    )
    try:
        broker_reg = get_user_broker_registry(uid, db=db)
        if resting is not None:
            from app.broker.base import BrokerOrderResponse, BrokerType

            quantity = resting.quantity
            ref_price = resting.price
            cancel_variety = resting.variety
            resp = BrokerOrderResponse(
                broker=BrokerType(broker_reg.selected_broker.value), order_id=resting.order_id,
                client_order_id="", trading_symbol=target_symbol, side=OrderSide.BUY,
                order_status=OrderStatus.SUBMITTED, requested_quantity=quantity, filled_quantity=0,
                average_fill_price=None, status_message="Resting stop-limit BUY at C2 high", is_live=True,
            )
        else:
            resp = broker_reg.route_strategy_order(req)
    except Exception as exc:
        logger.error("Live BUY submission failed for %s: %s", target_symbol, exc)
        setup.status_message = f"Live BUY order rejected ({target_symbol}): {exc}"
        setup.invalidation_reason = str(exc)
        setup.state = ThreeCandleState.INVALIDATED
        try:
            record_event(db, category="live_execution", event="live_order_rejected", severity="ERROR",
                         message=setup.status_message, instrument_identifier=target_symbol)
            persist_strategy_setup(db, setup)
        except Exception:
            pass
        return

    setup.selected_contract_id = target_symbol
    engine.record_entry_order_submitted(resp.order_id)
    record_event(
        db, category="live_execution", event="live_order_submitted",
        message=f"Live BUY {quantity} {target_symbol} sent to {resp.broker.value} (order {resp.order_id})",
        instrument_identifier=target_symbol,
        details={"order_id": resp.order_id, "quantity": quantity, "reference_price": str(ref_price), "side": option_side},
    )
    persist_strategy_setup(db, setup)
    logger.warning("LIVE BUY SENT: %s x%s ref ₹%s (order %s)", target_symbol, quantity, ref_price, resp.order_id)

    if not resp.is_live:
        # Broker adapter filled synchronously (sandbox): record immediately.
        engine.record_entry_fill(resp.average_fill_price or ref_price, resp.filled_quantity or quantity)
        persist_strategy_setup(db, setup)
        return

    adapter = _routed_adapter(broker_reg)
    order_id = resp.order_id

    def _confirm() -> None:
        final = _final_order_state(adapter, order_id, variety=cancel_variety)
        held = _broker_net_qty(adapter, target_symbol) if final is None else None
        # Broker not answering: ask again a few times before falling back to "assume filled".
        for _ in range(_UNKNOWN_RECHECKS):
            if final is not None or held is not None:
                break
            time.sleep(_UNKNOWN_RECHECK_SECONDS)
            try:
                final = adapter.fetch_live_order_status(order_id) if adapter is not None else None
            except Exception:
                final = None
            if final is not None and final.order_status in (OrderStatus.SUBMITTED, OrderStatus.PENDING):
                final = _final_order_state(adapter, order_id, variety=cancel_variety)
            held = _broker_net_qty(adapter, target_symbol) if final is None else None

        def _apply(session) -> None:
            if engine.setup is not setup or setup.state != ThreeCandleState.ORDER_PENDING:
                return
            filled = int(final.filled_quantity) if final is not None else 0
            if final is None and held is not None and held > 0:
                filled = min(held, quantity)
            if final is None and held is None:
                # Broker unreachable even after rechecks: assume filled so SL/target keep protecting
                # it; the exit path re-checks the demat quantity before selling, so it can never go short.
                filled = quantity
                record_event(session, category="live_execution", event="live_order_status_unknown", severity="ERROR",
                             message=(f"Live BUY {target_symbol} (order {order_id}): Angel One did not answer; "
                                      "treated as filled so SL/target protect it. Check the Angel One order book."),
                             instrument_identifier=target_symbol, details={"order_id": order_id})
            if filled > 0:
                avg = (final.average_fill_price if final is not None else None) or ref_price
                engine.record_entry_fill(Decimal(str(avg)), filled)
                record_event(
                    session, category="live_execution", event="live_order_filled",
                    message=f"Live BUY filled: {target_symbol} x{filled} @ ₹{avg}",
                    instrument_identifier=target_symbol,
                    details={"order_id": order_id, "filled_quantity": filled, "average_price": str(avg),
                             "stop_loss": str(setup.stop_loss_level), "target": str(setup.target_level)},
                )
                logger.warning("LIVE BUY FILLED: %s x%s @ ₹%s (SL %s / Target %s)",
                               target_symbol, filled, avg, setup.stop_loss_level, setup.target_level)
                # Exact-price target: a LIMIT SELL rests at the target right away.
                if uid:
                    try:
                        live_resting.place_target(uid, option_side, setup, target_symbol, filled)
                    except Exception as tgt_exc:
                        logger.error("Target LIMIT SELL placement failed for %s: %s", target_symbol, tgt_exc)
            else:
                reason = (final.status_message if final is not None else "") or (
                    final.order_status.value if final is not None else "not filled")
                setup.state = ThreeCandleState.INVALIDATED
                setup.invalidation_reason = f"Live BUY not filled at ₹{ref_price} (never bought above C2 high): {reason}"
                setup.status_message = f"Live BUY {target_symbol} not filled at ₹{ref_price} ({reason})"
                record_event(session, category="live_execution", event="live_order_rejected", severity="ERROR",
                             message=setup.status_message, instrument_identifier=target_symbol,
                             details={"order_id": order_id})
                logger.error(setup.status_message)
            persist_strategy_setup(session, setup)
            _invalidate_risk_cache(uid)

        _run_with_side_lock(uid, side, _apply)

    _start_background(f"live-buy-confirm-{order_id}", _confirm)


def record_live_target_fill(user_id: str, side: str, order: Any, final: Any) -> None:
    """The resting target LIMIT SELL filled at Angel One (seen in the order book): close the algo
    position at its fill price, even if the live ticks never showed the target being touched."""
    from app.strategy import user_strategy_registry as usr

    with usr._REGISTRY_LOCK:
        engine = usr._user_side_engines.get(user_id, {}).get(side)
    if engine is None:
        return

    def _apply(session) -> None:
        setup = engine.setup
        if not setup.has_active_position or setup.setup_id != order.setup_id:
            return
        avg = Decimal(str(final.average_fill_price or order.price))
        engine.record_exit_order_submitted(order.order_id)
        engine.record_exit_fill(avg)
        record_event(session, category="live_execution", event="live_exit_filled",
                     message=f"Live target LIMIT SELL filled at Angel One: {order.symbol} x{final.filled_quantity} @ ₹{avg}",
                     instrument_identifier=order.symbol, details={"order_id": order.order_id, "exit_reason": "TARGET"})
        persist_strategy_setup(session, setup)
        _invalidate_risk_cache(user_id)
        logger.warning("LIVE TARGET FILLED (order book): %s x%s @ ₹%s", order.symbol, final.filled_quantity, avg)

    _run_with_side_lock(user_id, side, _apply)


def submit_live_exit(
    db: SessionLocal,
    engine: ThreeCandleStrategyEngine,
    exit_reason: str,
    tick: Optional[LiveTick] = None,
    side: Optional[str] = None,
    wait: bool = False,
) -> dict[str, Any]:
    """
    Sell this engine's live position. Quantity = demat net quantity capped at the algo's entry
    quantity. Returns a result dict: {status: FILLED|SUBMITTED|FLAT|FAILED, ...}.
    With wait=True the fill is confirmed before returning (used by square-off).
    """
    from app.broker.base import BrokerOrderRequest, OrderProduct, OrderSide, OrderType
    from app.broker.registry import get_user_broker_registry

    setup = engine.setup
    uid = getattr(setup, "user_id", None) or (db.info.get("user_id") if hasattr(db, "info") else None)
    symbol = setup.selected_contract_id
    if not symbol:
        return {"status": "FAILED", "error": "No contract on setup"}
    option_side = _side_of(symbol, side)
    binding = _live_binding(uid, symbol, option_side)
    expected = setup.entry_quantity or (
        max(1, int(binding.get("lots") or 1)) * int(binding.get("lot_size") or 65)
    )
    prev_state = setup.state

    broker_reg = get_user_broker_registry(uid, db=db)
    adapter = _routed_adapter(broker_reg)
    is_live = broker_reg.is_live_trading_enabled()
    exit_ref, _ = resolve_live_option_price(
        symbol, user_id=uid, setup_premium=setup.option_live_premium, tick=tick, is_exit=True, db=db,
    )

    # The resting target LIMIT SELL is resolved first: on a target exit it is the fill (exact price);
    # on any other exit it is cancelled before the market SELL, so the position is never sold twice.
    if is_live and uid:
        from app.broker.base import OrderStatus
        from app.execution import live_resting

        tgt_order, tgt_final = live_resting.settle_target_before_exit(uid, option_side, adapter, exit_reason)
        if tgt_order is not None and tgt_final is not None and tgt_final.order_status == OrderStatus.FILLED:
            avg = tgt_final.average_fill_price or tgt_order.price
            engine.record_exit_order_submitted(tgt_order.order_id)
            engine.record_exit_fill(Decimal(str(avg)))
            record_event(db, category="live_execution", event="live_exit_filled",
                         message=f"Live target LIMIT SELL filled: {symbol} x{tgt_final.filled_quantity} @ ₹{avg}",
                         instrument_identifier=symbol, details={"order_id": tgt_order.order_id, "exit_reason": "TARGET"})
            persist_strategy_setup(db, setup)
            _invalidate_risk_cache(uid)
            return {"status": "FILLED", "quantity": tgt_final.filled_quantity, "price": avg, "order_id": tgt_order.order_id}

    held = _broker_net_qty(adapter, symbol) if is_live else None
    if held is not None and held <= 0:
        # Nothing left in the demat (closed manually / already sold): close the algo position, no order.
        engine.record_exit_order_submitted("DEMAT_FLAT")
        engine.record_exit_fill(exit_ref or setup.option_entry_avg_price or Decimal("0"))
        record_event(db, category="live_execution", event="live_exit_skipped", severity="WARNING",
                     message=f"{symbol}: no open quantity in demat; algo position closed without order ({exit_reason})",
                     instrument_identifier=symbol)
        persist_strategy_setup(db, setup)
        return {"status": "FLAT", "quantity": 0, "price": exit_ref}
    qty = min(held, expected) if held is not None else expected

    req = BrokerOrderRequest(
        trading_symbol=symbol,
        symbol_token=_symbol_token(symbol, binding),
        exchange="NFO",
        side=OrderSide.SELL,
        quantity=qty,
        price=exit_ref,
        order_type=OrderType.MARKET,
        product_type=OrderProduct.MIS,
        client_order_id=f"EXIT{option_side}{setup.setup_id[:8]}",
    )
    try:
        resp = broker_reg.route_strategy_order(req)
    except Exception as exc:
        logger.error("Live SELL (%s) submission failed for %s: %s", exit_reason, symbol, exc)
        setup.status_message = f"Live SELL exit failed ({symbol}): {exc} — retrying"
        try:
            record_event(db, category="live_execution", event="live_exit_rejected", severity="ERROR",
                         message=setup.status_message, instrument_identifier=symbol)
            persist_strategy_setup(db, setup)
        except Exception:
            pass
        return {"status": "FAILED", "error": str(exc), "quantity": qty}

    engine.record_exit_order_submitted(resp.order_id)
    record_event(
        db, category="live_execution", event="live_exit_submitted",
        message=f"Live SELL {qty} {symbol} sent ({exit_reason}, order {resp.order_id})",
        instrument_identifier=symbol,
        details={"order_id": resp.order_id, "exit_reason": exit_reason, "quantity": qty},
    )
    persist_strategy_setup(db, setup)
    logger.warning("LIVE SELL SENT (%s): %s x%s (order %s)", exit_reason, symbol, qty, resp.order_id)

    if not resp.is_live:
        engine.record_exit_fill(resp.average_fill_price or exit_ref or Decimal("0"))
        persist_strategy_setup(db, setup)
        return {"status": "FILLED", "quantity": qty, "price": resp.average_fill_price or exit_ref, "order_id": resp.order_id}

    order_id = resp.order_id
    outcome: dict[str, Any] = {"status": "SUBMITTED", "quantity": qty, "order_id": order_id, "price": exit_ref}

    def _apply_final(session, final) -> None:
        if engine.setup is not setup or setup.state != ThreeCandleState.EXIT_ORDER_PENDING:
            return
        filled = int(final.filled_quantity) if final is not None else 0
        if final is None:
            # Unknown outcome: trust the demat quantity.
            left = _broker_net_qty(adapter, symbol)
            filled = qty if left is not None and left <= max(0, (held or qty) - qty) else 0
        avg = (final.average_fill_price if final is not None else None) or exit_ref or Decimal("0")
        if filled >= qty:
            engine.record_exit_fill(Decimal(str(avg)))
            record_event(session, category="live_execution", event="live_exit_filled",
                         message=f"Live SELL filled ({exit_reason}): {symbol} x{filled} @ ₹{avg}",
                         instrument_identifier=symbol, details={"order_id": order_id})
            logger.warning("LIVE SELL FILLED (%s): %s x%s @ ₹%s", exit_reason, symbol, filled, avg)
            outcome.update(status="FILLED", price=avg)
        else:
            # Rejected / partial: keep the rest monitored and let the next tick retry the exit.
            remaining = qty - filled
            setup.entry_quantity = max(1, (setup.entry_quantity or qty) - filled)
            setup.state = prev_state if prev_state != ThreeCandleState.EXIT_ORDER_PENDING else ThreeCandleState.POSITION_OPEN
            reason = (final.status_message if final is not None else "") or "not filled"
            setup.status_message = f"Live SELL {symbol} not fully filled ({reason}); {remaining} qty still open — retrying"
            record_event(session, category="live_execution", event="live_exit_rejected", severity="ERROR",
                         message=setup.status_message, instrument_identifier=symbol, details={"order_id": order_id})
            logger.error(setup.status_message)
            outcome.update(status="FAILED", error=reason, filled=filled)
        persist_strategy_setup(session, setup)
        _invalidate_risk_cache(uid)

    if wait:
        _apply_final(db, _final_order_state(adapter, order_id))
        return outcome

    def _confirm() -> None:
        final = _final_order_state(adapter, order_id)
        _run_with_side_lock(uid, side, lambda session: _apply_final(session, final))

    _start_background(f"live-sell-confirm-{order_id}", _confirm)
    return outcome


def _execute_live_exit(
    db: SessionLocal,
    engine: ThreeCandleStrategyEngine,
    tick: Optional[LiveTick],
    exit_reason: str = "MANUAL_EXIT",
    side: Optional[str] = None,
) -> None:
    """Strategy SL / target / max-loss exit: real SELL of the held quantity, throttled retries."""
    setup = engine.setup
    if setup.state == ThreeCandleState.EXIT_ORDER_PENDING or not setup.has_active_position:
        return
    now_mono = time.monotonic()
    last = _LIVE_EXIT_LAST_ATTEMPT.get(id(engine), 0.0)
    if now_mono - last < _LIVE_EXIT_RETRY_SECONDS:
        return
    _LIVE_EXIT_LAST_ATTEMPT[id(engine)] = now_mono
    submit_live_exit(db, engine, exit_reason, tick=tick, side=side, wait=False)
