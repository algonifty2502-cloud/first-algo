"""
Mandatory square-off orchestration for Emergency Stop and intraday square-off time.

Both triggers follow the same strict sequence for a user:
  1. Stop the algo first (CE, PE and legacy engines -> data_feed_valid=False) so no new
     entry can fire while positions are being closed.
  2. Cancel any pending (unfilled) paper orders.
  3. Square off EVERY open position at that exact strike's live market rate
     (live tick / Angel One LTP for that contract; never a fixed or setup-derived price).
  4. Record an audit event and publish a per-user notification the dashboard polls.

The algo is stopped even when there is no open position.
"""
from __future__ import annotations

import logging
import threading
import time as pytime
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from itertools import count
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record_event

logger = logging.getLogger(__name__)

EMERGENCY_STOP = "EMERGENCY_STOP"
INTRADAY_SQUARE_OFF = "INTRADAY_SQUARE_OFF"

# A live price older than this is not trusted while a fresher broker quote can be fetched.
LIVE_PRICE_MAX_AGE_SECONDS = 5.0
_EXEC_LOCK_TIMEOUT_SECONDS = 5.0

_USER_SQUARE_OFF_LOCKS: dict[str, threading.Lock] = {}
_USER_SQUARE_OFF_LOCKS_GUARD = threading.Lock()

_EVENT_IDS = count(1)
_EVENTS_LOCK = threading.Lock()
_USER_EVENTS: dict[str, deque[dict[str, Any]]] = {}

# user_id -> monotonic time of the last intraday square-off attempt (throttles retries on failure)
_INTRADAY_LAST_ATTEMPT: dict[str, float] = {}
_INTRADAY_RETRY_SECONDS = 15.0


@dataclass
class ClosedPosition:
    instrument_identifier: str
    quantity: int
    exit_price: str
    price_source: str
    order_id: Optional[str] = None
    realized_pnl: Optional[str] = None


@dataclass
class FailedPosition:
    instrument_identifier: str
    quantity: int
    error: str


@dataclass
class SquareOffReport:
    reason: str
    triggered_at: str
    execution_mode: str
    algo_stopped: bool = True
    closed: list[ClosedPosition] = field(default_factory=list)
    failed: list[FailedPosition] = field(default_factory=list)
    cancelled_orders: list[str] = field(default_factory=list)
    message: str = ""
    event_id: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Strict live price for the exact strike being squared off
# ---------------------------------------------------------------------------
def _aware(at: Optional[datetime]) -> Optional[datetime]:
    if at is None:
        return None
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at


def _is_fresh(at: Optional[datetime], now: datetime) -> bool:
    return at is not None and (now - at).total_seconds() <= LIVE_PRICE_MAX_AGE_SECONDS


def resolve_strict_live_exit_price(
    symbol: str,
    user_id: Optional[str],
    db: Optional[Session] = None,
) -> tuple[Optional[Decimal], str]:
    """
    Return `(price, source)` for the given option contract, using its own live market rate.

    Priority:
      1. Fresh live tick for this contract (feed / candle aggregator, <= 5s old).
      2. Angel One REST LTP for this contract's token (when the broker session is live).
      3. Latest live tick for this contract even if older than 5s.
      4. Latest stored 1m/5m candle close for this contract.
    Nothing else (no setup premium of another strike, no hardcoded constant) is used.
    """
    now = datetime.now(timezone.utc)
    candidates: list[tuple[Decimal, Optional[datetime], str]] = []
    token: Optional[str] = None

    try:
        from app.market_data.candle_aggregator import candle_aggregator

        agg = candle_aggregator._last_ltp.get(symbol)
        if agg is not None and Decimal(str(agg)) > 0:
            candidates.append((Decimal(str(agg)), _aware(candle_aggregator._last_tick_time.get(symbol)), "LIVE_TICK"))
    except Exception:
        pass

    try:
        from app.market_data.angel_one_feed import angel_one_feed
        from app.options.live_market_service import live_option_service

        inst = live_option_service.get_instrument_by_symbol(symbol)
        if inst and inst.get("token"):
            token = str(inst["token"])
        # Only this contract's own tick counts, timed by its own arrival. (The feed's last_tick_at
        # belongs to whichever token ticked last, usually the NIFTY index, so it says nothing about
        # how old this contract's price is; a price stored under the symbol name by an earlier REST
        # quote has no tick time at all and is never treated as live.)
        feed_px = angel_one_feed.last_ltp.get(token) if token else None
        if feed_px is not None and Decimal(str(feed_px)) > 0:
            tick_at = getattr(angel_one_feed, "last_tick_at_by_token", {}).get(token)
            candidates.append((Decimal(str(feed_px)), _aware(tick_at), "LIVE_FEED"))
    except Exception:
        pass

    fresh = [c for c in candidates if _is_fresh(c[1], now)]
    if fresh:
        best = max(fresh, key=lambda c: c[1])
        return best[0], best[2]

    if user_id and token:
        try:
            from app.broker.base import BrokerType
            from app.broker.registry import get_user_broker_registry
            from app.market_data.angel_one_feed import angel_one_feed

            adapter = get_user_broker_registry(user_id).get_adapter(BrokerType.ANGEL_ONE)
            is_live = bool(
                getattr(adapter, "_connected", False)
                and (getattr(adapter, "_live_authenticated", False) or not getattr(adapter, "_sandbox", True))
            )
            if is_live:
                q = adapter.fetch_quote(mode="LTP", exchange="NFO", token=token)
                fetched = (q.get("data") or {}).get("fetched") or []
                if fetched and fetched[0].get("ltp"):
                    px = Decimal(str(fetched[0]["ltp"]))
                    if px > 0:
                        angel_one_feed.last_ltp[token] = px
                        angel_one_feed.last_ltp[symbol] = px
                        getattr(angel_one_feed, "last_tick_at_by_token", {})[token] = datetime.now(timezone.utc)
                        return px, "ANGEL_ONE_LTP"
        except Exception as exc:
            logger.warning("Square-off LTP fetch failed for %s (%s): %s", symbol, token, exc)

    if candidates:
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        best = max(candidates, key=lambda c: c[1] or epoch)
        return best[0], f"{best[2]}_LAST"

    if db is not None:
        try:
            from app.market_data.models import CandleRecord

            latest = db.scalar(
                select(CandleRecord)
                .where(CandleRecord.instrument_id == symbol, CandleRecord.timeframe_minutes.in_([1, 5]))
                .order_by(CandleRecord.timestamp.desc())
                .limit(1)
            )
            if latest is not None and Decimal(latest.close) > 0:
                return Decimal(latest.close), "LAST_CANDLE_CLOSE"
        except Exception:
            pass

    return None, "UNAVAILABLE"


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
def publish_risk_event(user_id: Optional[str], report: SquareOffReport) -> int:
    key = user_id or "__default__"
    with _EVENTS_LOCK:
        event_id = next(_EVENT_IDS)
        report.event_id = event_id
        payload = report.to_dict()
        _USER_EVENTS.setdefault(key, deque(maxlen=20)).append(payload)
    return event_id


def latest_risk_event(user_id: Optional[str]) -> Optional[dict[str, Any]]:
    key = user_id or "__default__"
    with _EVENTS_LOCK:
        events = _USER_EVENTS.get(key)
        return dict(events[-1]) if events else None


def clear_user_risk_state(user_id: str) -> None:
    with _EVENTS_LOCK:
        _USER_EVENTS.pop(user_id, None)
    _INTRADAY_LAST_ATTEMPT.pop(user_id, None)


# ---------------------------------------------------------------------------
# Core orchestration
# ---------------------------------------------------------------------------
def _user_lock(user_id: Optional[str]) -> threading.Lock:
    key = user_id or "__default__"
    with _USER_SQUARE_OFF_LOCKS_GUARD:
        lock = _USER_SQUARE_OFF_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _USER_SQUARE_OFF_LOCKS[key] = lock
        return lock


def stop_user_algo(db: Session, user_id: Optional[str], reason: str = "PAUSED") -> None:
    """Disable CE, PE and legacy strategy engines for the user (no new entries)."""
    from app.strategy.algo_state import set_algo_running
    from app.strategy.three_candle_service import persist_strategy_setup

    try:
        set_algo_running(user_id, False, db, reason=reason)
    except Exception as exc:
        logger.error("Could not persist algo OFF state (%s) for %s: %s", reason, user_id, exc)
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines, get_user_strategy_engine

    engines = [get_user_strategy_engine(user_id, db)]
    if user_id:
        engines.extend(get_user_dual_strategy_engines(user_id, db).values())
    for eng in engines:
        eng.setup.data_feed_valid = False
    for eng in engines:
        try:
            persist_strategy_setup(db, eng.setup)
        except Exception as exc:
            logger.warning("Could not persist stopped algo state: %s", exc)
            try:
                db.rollback()
            except Exception:
                pass


def _acquire_exec_locks(user_id: Optional[str]) -> list[threading.Lock]:
    """Hold the per-side execution locks so no tick-driven entry/exit races the square-off."""
    from app.execution.paper_bridge import _get_exec_lock

    held: list[threading.Lock] = []
    for side in ("CE", "PE", None):
        lock = _get_exec_lock(user_id, side)
        if lock.acquire(timeout=_EXEC_LOCK_TIMEOUT_SECONDS):
            held.append(lock)
        else:
            logger.warning("Square-off proceeding without exec lock for side %s (user %s)", side, user_id)
    return held


def _cancel_pending_paper_orders(db: Session) -> list[str]:
    from app.execution.models import PaperOrderRecord
    from app.execution.service import PENDING_STATUSES, cancel_paper_order

    cancelled: list[str] = []
    pending = list(db.scalars(select(PaperOrderRecord).where(PaperOrderRecord.status.in_(PENDING_STATUSES))))
    for order in pending:
        try:
            cancel_paper_order(db, order.order_id)
            cancelled.append(order.order_id)
        except Exception as exc:
            logger.warning("Could not cancel pending order %s: %s", order.order_id, exc)
            db.rollback()
    return cancelled


def _square_off_paper_positions(db: Session, user_id: Optional[str], reason: str, report: SquareOffReport) -> None:
    from app.execution.models import PaperPositionRecord
    from app.execution.service import exit_paper_position

    open_positions = list(
        db.scalars(
            select(PaperPositionRecord)
            .where(PaperPositionRecord.status == "OPEN")
            .order_by(PaperPositionRecord.opened_at.asc())
        )
    )
    for pos in open_positions:
        symbol = pos.instrument_identifier
        qty = int(pos.quantity)
        price, source = resolve_strict_live_exit_price(symbol, user_id, db)
        if price is None:
            # No live rate exists anywhere: still close (safety first) at entry price, clearly flagged.
            price, source = Decimal(pos.average_entry_price), "NO_LIVE_RATE_ENTRY_PRICE"
            logger.error("No live rate for %s during %s; closing at entry price %s", symbol, reason, price)
        try:
            order = exit_paper_position(db, exit_reason=reason, custom_exit_price=price, instrument_identifier=symbol)
            db.refresh(pos)
            report.closed.append(
                ClosedPosition(
                    instrument_identifier=symbol,
                    quantity=qty,
                    exit_price=str(price.quantize(Decimal("0.01"))),
                    price_source=source,
                    order_id=order.order_id,
                    realized_pnl=str(pos.realized_pnl) if getattr(pos, "realized_pnl", None) is not None else None,
                )
            )
        except Exception as exc:
            logger.exception("Square-off failed for %s: %s", symbol, exc)
            db.rollback()
            report.failed.append(FailedPosition(instrument_identifier=symbol, quantity=qty, error=str(exc)))


def _square_off_live_positions(db: Session, user_id: Optional[str], reason: str, report: SquareOffReport) -> None:
    """LIVE mode: SELL every algo-held option position (demat quantity) through the user's routed broker."""
    from app.execution.paper_bridge import submit_live_exit
    from app.strategy.three_candle_engine import ThreeCandleState
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines, get_user_strategy_engine

    engines: list[tuple[Optional[str], Any]] = []
    if user_id:
        engines.extend(get_user_dual_strategy_engines(user_id, db).items())
    engines.append((None, get_user_strategy_engine(user_id, db)))

    seen: set[str] = set()
    for side, eng in engines:
        s = eng.setup
        if not s.has_active_position or not s.selected_contract_id or s.selected_contract_id in seen:
            continue
        symbol = s.selected_contract_id
        seen.add(symbol)
        if s.state == ThreeCandleState.EXIT_ORDER_PENDING:
            # The strategy's own SELL is already working at the broker; do not double-sell.
            report.failed.append(FailedPosition(instrument_identifier=symbol, quantity=s.entry_quantity or 0,
                                                error="Exit order already pending at broker"))
            continue
        try:
            result = submit_live_exit(db, eng, reason, side=side, wait=True)
        except Exception as exc:
            logger.exception("LIVE square-off failed for %s: %s", symbol, exc)
            report.failed.append(FailedPosition(instrument_identifier=symbol, quantity=s.entry_quantity or 0, error=str(exc)))
            continue
        qty = int(result.get("quantity") or 0)
        if result.get("status") in ("FILLED", "FLAT"):
            px = result.get("price")
            report.closed.append(
                ClosedPosition(
                    instrument_identifier=symbol,
                    quantity=qty,
                    exit_price=str(Decimal(str(px)).quantize(Decimal("0.01"))) if px else "MARKET",
                    price_source="BROKER_FILL" if result.get("status") == "FILLED" else "DEMAT_ALREADY_FLAT",
                    order_id=result.get("order_id"),
                )
            )
        else:
            report.failed.append(FailedPosition(instrument_identifier=symbol, quantity=qty,
                                                error=str(result.get("error") or result.get("status"))))


def _report_real_positions_in_paper(user_id: Optional[str], report: SquareOffReport) -> None:
    """PAPER mode but a real position is still open (LIVE was switched off meanwhile): say so, loudly."""
    from app.execution.live_state import real_exposure

    for symbol in real_exposure(user_id):
        report.failed.append(FailedPosition(
            instrument_identifier=symbol, quantity=0,
            error="REAL position open in Angel One but LIVE mode is OFF: close it in the Angel One app"))


def _square_off_unknown_live_positions(db: Session, user_id: Optional[str], reason: str, report: SquareOffReport) -> None:
    """After the known positions: sell whatever the algo's own BUY orders left in the demat."""
    from app.execution import live_resting, live_safety
    from app.execution.paper_bridge import _broker_net_qty

    if not user_id:
        return
    reg, adapter = live_resting._live_route(user_id)
    if reg is None or not hasattr(adapter, "fetch_order_book"):
        return
    # BUYs still waiting at the exchange go first, so nothing new fills after the square-off.
    for side in ("CE", "PE"):
        with live_resting.key_lock(user_id, side):
            order = live_resting.get(user_id, side, "ENTRY")
            if order is not None:
                live_resting._cancel_entry(user_id, side, order, reg, adapter, reason)
    pytime.sleep(live_safety.RECHECK_SECONDS)
    rows = live_safety.read_book(adapter)
    if rows is None:
        report.failed.append(FailedPosition(
            instrument_identifier="Angel One order book", quantity=0,
            error="could not be read; check the Angel One app for open positions"))
        return
    known = {c.instrument_identifier for c in report.closed} | {f.instrument_identifier for f in report.failed}
    for symbol in dict.fromkeys(r.symbol for r in rows if r.kind and r.buy and r.filled):
        qty = live_safety._stray_quantity(rows, symbol)
        if qty <= 0 or symbol in known:
            continue
        held = _broker_net_qty(adapter, symbol)
        if held is not None and held <= 0:
            continue
        buy = [r for r in rows if r.symbol == symbol and r.kind and r.buy and r.filled][-1]
        for row in rows:
            if row.symbol == symbol and row.open and row.kind == "ALGOT":
                live_resting.cancel_or_watch(adapter, live_resting.RestingOrder(
                    "TARGET", user_id, buy.leg, "", symbol, row.order_id, row.price, row.quantity, row.variety,
                    pytime.monotonic()))
        qty = min(qty, held) if held is not None else qty
        try:
            order_id = live_safety.sell_now(reg, user_id, buy.leg, symbol, qty, buy.setup)
        except Exception as exc:
            report.failed.append(FailedPosition(instrument_identifier=symbol, quantity=qty, error=str(exc)))
            continue
        final = adapter.wait_for_order_final(order_id) if hasattr(adapter, "wait_for_order_final") else None
        if final is not None and final.filled_quantity >= qty:
            report.closed.append(ClosedPosition(
                instrument_identifier=symbol, quantity=qty, exit_price=str(final.average_fill_price or "MARKET"),
                price_source="BROKER_FILL", order_id=order_id))
        else:
            report.failed.append(FailedPosition(
                instrument_identifier=symbol, quantity=qty,
                error=(final.status_message if final is not None else "") or "SELL not confirmed yet"))


def _build_message(report: SquareOffReport) -> str:
    title = "Emergency Stop" if report.reason == EMERGENCY_STOP else "Intraday square-off"
    if report.closed:
        legs = ", ".join(f"{c.instrument_identifier} x{c.quantity} @ ₹{c.exit_price}" for c in report.closed)
        msg = f"{title}: squared off {len(report.closed)} position(s) at live rate — {legs}. Algo stopped."
    else:
        msg = f"{title}: Algo stopped." if report.failed else f"{title}: no open positions. Algo stopped."
    if report.failed:
        msg += " FAILED to close: " + ", ".join(f"{f.instrument_identifier} ({f.error})" for f in report.failed) + "."
    return msg


def square_off_all_and_stop_algo(db: Session, user_id: Optional[str], reason: str) -> SquareOffReport:
    """Stop the algo and square off every open position for `user_id` at live strike rates."""
    if user_id:
        db.info["user_id"] = user_id
    from app.execution.paper_bridge import is_paper_trading_mode, _invalidate_risk_cache

    is_paper = is_paper_trading_mode(user_id)
    report = SquareOffReport(
        reason=reason,
        triggered_at=datetime.now(timezone.utc).isoformat(),
        execution_mode="PAPER" if is_paper else "LIVE",
    )

    with _user_lock(user_id):
        # 1. Stop algo before touching positions -> no new entries can sneak in.
        stop_user_algo(db, user_id, reason)
        held = _acquire_exec_locks(user_id)
        try:
            # Re-assert after locks: a tick may have flipped state while we waited.
            stop_user_algo(db, user_id, reason)
            if is_paper:
                report.cancelled_orders = _cancel_pending_paper_orders(db)
                _square_off_paper_positions(db, user_id, reason, report)
                _report_real_positions_in_paper(user_id, report)
            else:
                _square_off_live_positions(db, user_id, reason, report)
                _square_off_unknown_live_positions(db, user_id, reason, report)
        finally:
            for lock in held:
                lock.release()
        _invalidate_risk_cache(user_id)

    report.message = _build_message(report)
    try:
        record_event(
            db,
            category="risk",
            event="emergency_square_off" if reason == EMERGENCY_STOP else "intraday_square_off",
            severity="ERROR" if report.failed else "WARNING",
            message=report.message,
            details={
                "reason": reason,
                "execution_mode": report.execution_mode,
                "closed": [asdict(c) for c in report.closed],
                "failed": [asdict(f) for f in report.failed],
                "cancelled_orders": report.cancelled_orders,
                "algo_stopped": True,
            },
        )
        db.commit()
    except Exception as exc:
        logger.warning("Could not record square-off audit event: %s", exc)
        db.rollback()

    publish_risk_event(user_id, report)
    if report.failed and (not is_paper or any("REAL position" in f.error for f in report.failed)):
        from app.execution import live_alerts

        live_alerts.notify(user_id, "Square-off FAILED - position still open", report.message, key="square-off")
    logger.warning("[%s] user=%s %s", reason, user_id, report.message)
    return report


# ---------------------------------------------------------------------------
# Intraday square-off watchdog (runs independently of ticks)
# ---------------------------------------------------------------------------
def _user_algo_running_or_holding(side_engines: dict[str, Any], legacy: Any) -> bool:
    engines = list(side_engines.values()) + ([legacy] if legacy is not None else [])
    return any(
        getattr(e.setup, "data_feed_valid", False) or getattr(e.setup, "has_active_position", False)
        for e in engines
    )


def run_intraday_square_off_check(now: Optional[datetime] = None) -> list[tuple[str, SquareOffReport]]:
    """
    For every user whose algo is running (or still holds a position), square off everything and
    stop the algo once the user's configured square-off time (IST) is reached.
    A failed close is retried every 15s until every position is flat.
    """
    from app import db as app_db
    from app.risk.engine import square_off_due
    from app.risk.guard import square_off_time_for, user_is_live
    from app.risk.service import read_risk_settings
    from app.strategy import user_strategy_registry as reg

    now = now or datetime.now(timezone.utc)
    with reg._REGISTRY_LOCK:
        user_ids = set(reg._user_strategy_engines) | {u for u in reg._user_side_engines if u != "__default__"}
        snapshot = {
            uid: (dict(reg._user_side_engines.get(uid, {})), reg._user_strategy_engines.get(uid))
            for uid in user_ids
        }

    results: list[tuple[str, SquareOffReport]] = []
    for uid, (side_engines, legacy) in snapshot.items():
        if not _user_algo_running_or_holding(side_engines, legacy):
            continue
        last = _INTRADAY_LAST_ATTEMPT.get(uid)
        # A real position with LIVE switched off cannot be sold from here: remind, do not flood the log.
        from app.execution.live_state import is_live_now, real_exposure

        retry = _INTRADAY_RETRY_SECONDS if is_live_now(uid) or not real_exposure(uid) else 600.0
        if last is not None and pytime.monotonic() - last < retry:
            continue
        try:
            with app_db.SessionLocal() as session:
                session.info["user_id"] = uid
                risk = read_risk_settings(session)
                if risk.emergency_stop:
                    # Safety net: emergency stop is active but the algo is still running
                    # (e.g. restored after restart) -> stop it and flatten immediately.
                    reason = EMERGENCY_STOP
                elif square_off_due(now, square_off_time_for(risk, user_is_live(uid, session))):
                    reason = INTRADAY_SQUARE_OFF
                else:
                    continue
                _INTRADAY_LAST_ATTEMPT[uid] = pytime.monotonic()
                report = square_off_all_and_stop_algo(session, uid, reason)
                results.append((uid, report))
        except Exception as exc:
            logger.exception("Intraday square-off check failed for user %s: %s", uid, exc)
    return results


def intraday_square_off_window_closed(db: Session, now: Optional[datetime] = None) -> bool:
    """True when the user's configured square-off time has already passed today (IST)."""
    from app.risk.engine import square_off_due
    from app.risk.service import read_risk_settings

    from app.risk.guard import square_off_time_for, user_is_live

    risk = read_risk_settings(db)
    uid = db.info.get("user_id") if hasattr(db, "info") else None
    return square_off_due(now or datetime.now(timezone.utc), square_off_time_for(risk, user_is_live(uid, db)))


class SquareOffWatchdog:
    def __init__(self, interval_seconds: float = 1.0) -> None:
        self.interval_seconds = interval_seconds
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="intraday-square-off-watchdog", daemon=True)
        self._thread.start()
        logger.info("Intraday square-off watchdog started (every %.1fs)", self.interval_seconds)

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            started = pytime.monotonic()
            try:
                run_intraday_square_off_check()
            except Exception:
                logger.exception("Intraday square-off watchdog iteration failed")
            self._stop.wait(max(0.1, self.interval_seconds - (pytime.monotonic() - started)))


square_off_watchdog = SquareOffWatchdog()
