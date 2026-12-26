"""LIVE orders of the CE / PE strategy legs: order style, resting orders and the reconciler.

Order style (setting `live_order_type`):

  MARKET (default) : nothing waits at the exchange. A tick above C2 high sends a MARKET BUY, a tick at
           the target or below the stop loss sends a MARKET SELL. An order is not missed because
           nobody trades at one exact price; the price paid is the market's price of that moment.
           While a setup waits for its breakout the risk checks are kept ready ("armed"), so the
           BUY goes out without waiting for the database or the demat.
  LIMIT  : the exact-price style described below (kept as a switch back).

LIMIT style: no worse fill than the strategy's own levels.

  Entry  : as soon as a setup is valid (WAITING_FOR_THIRD_CANDLE_BREAKOUT), a STOP-LIMIT BUY rests at
           the exchange with trigger = limit = C2 high. It fills at C2 high or better, or not at all
           if the price jumps past it (the setup is then reported as missed, never bought higher).
  Target : as soon as the BUY fills, a LIMIT SELL rests at the target (rounded up to the 0.05 tick),
           so it fills at the target or better.
  Stop   : unchanged SL-M behaviour (the user's choice): when the SL breaks, a MARKET SELL goes out,
           after the resting target order is cancelled so the position can never be sold twice.

A background reconciler places / cancels the entry order from the engine's state (so Pause,
expiry, invalidation, strike change, CE/PE switch-off and square-off all cancel it), notices a
resting BUY that the exchange filled before our ticks showed a breakout, keeps cancelling an order
whose cancel was not confirmed, and runs the live_safety checks (order book, demat, REST prices).
No new BUY goes out before the user's order book was read once after a server start.

The strategy engine is not changed: this module only reads its state.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, Optional

logger = logging.getLogger(__name__)

TICK = Decimal("0.05")
RECONCILE_INTERVAL_SECONDS = 0.5
STATUS_CHECK_DELAY_SECONDS = 1.5
TARGET_CHECK_SECONDS = 3.0  # how often a resting target's fill is read from the order book
ENTRY_TAG = "ALGOE"
TARGET_TAG = "ALGOT"


def tick_up(price: Decimal) -> Decimal:
    return (Decimal(str(price)) / TICK).to_integral_value(rounding=ROUND_CEILING) * TICK


def tick_down(price: Decimal) -> Decimal:
    return (Decimal(str(price)) / TICK).to_integral_value(rounding=ROUND_FLOOR) * TICK


@dataclass
class RestingOrder:
    kind: str            # "ENTRY", "TARGET", or "ASSUMED" (a BUY whose fill is not confirmed yet)
    user_id: str
    side: str            # "CE" / "PE"
    setup_id: str
    symbol: str
    order_id: str
    price: Decimal
    quantity: int
    variety: str         # Angel One variety used to cancel it: STOPLOSS (entry) / NORMAL (target)
    placed_at: float
    checked: bool = False
    last_check: float = 0.0   # monotonic time of the last status read / cancel attempt
    partial_checks: int = 0


_ORDERS: dict[tuple[str, str, str], RestingOrder] = {}
_FAILED_ENTRY: dict[tuple[str, str], str] = {}  # (user, side) -> setup_id whose resting BUY failed
_KEY_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_STATE_LOCK = threading.Lock()
_SCANNED: set[str] = set()  # users whose order book was read since this server started
_WATCH: dict[str, RestingOrder] = {}  # order_id -> order whose cancel is not confirmed yet
_SUSPENDED: set[str] = set()  # users being switched to PAPER / disconnected: no new orders
_WAKE = threading.Event()
_THREAD: Optional[threading.Thread] = None
CANCEL_RETRY_SECONDS = 1.5
EXIT_CANCEL_WAIT_SECONDS = 1.0
ENTRY_RETRY_SECONDS = 2.0
_RETRY_ENTRY_AT: dict[tuple[str, str], float] = {}
ARM_EVERY_SECONDS = 3.0
ARM_VALID_SECONDS = 12.0
_ARMED: dict[tuple[str, str], tuple[str, float, Optional[str]]] = {}  # (user, side) -> (setup, when, block)
AUTO_RECONCILE = True  # tests switch the background loop off and call reconcile_once() themselves


def key_lock(user_id: str, side: str) -> threading.Lock:
    with _STATE_LOCK:
        lock = _KEY_LOCKS.get((user_id, side))
        if lock is None:
            lock = _KEY_LOCKS[(user_id, side)] = threading.Lock()
        return lock


def get(user_id: str, side: str, kind: str) -> Optional[RestingOrder]:
    with _STATE_LOCK:
        return _ORDERS.get((user_id, side, kind))


def _put(order: RestingOrder) -> None:
    with _STATE_LOCK:
        _ORDERS[(order.user_id, order.side, order.kind)] = order


def _pop(user_id: str, side: str, kind: str) -> Optional[RestingOrder]:
    with _STATE_LOCK:
        return _ORDERS.pop((user_id, side, kind), None)


def reset() -> None:
    """Tests only."""
    from app.execution import live_safety

    live_safety.reset()
    with _STATE_LOCK:
        _WATCH.clear()
        _RETRY_ENTRY_AT.clear()
        _ARMED.clear()
        _SUSPENDED.clear()
        _ORDERS.clear()
        _FAILED_ENTRY.clear()
        _SCANNED.clear()


# ----------------------------------------------------------------- broker plumbing


def _live_route(user_id: str):
    """(registry, adapter) when the user trades LIVE through a real broker session, else (None, None).

    Reads only the in-memory registry (never the database): a user trading LIVE always has one,
    and the reconciler must not open database sessions for every user twice a second.
    """
    from app.broker import registry as broker_registry
    from app.execution.live_lease import live_lease

    with broker_registry._REGISTRY_LOCK:
        reg = broker_registry._user_broker_registries.get(user_id)
    if reg is None or not reg.is_live_trading_enabled() or not live_lease.is_owner():
        return None, None
    try:
        adapter = reg.get_adapter(reg.selected_broker)
    except Exception:
        return None, None
    if not getattr(adapter, "can_place_real_orders", False):
        return None, None
    return reg, adapter


def _order_request(symbol: str, token: Optional[str], side_buy: bool, qty: int, price: Decimal,
                   trigger: Optional[Decimal], tag: str):
    from app.broker.base import BrokerOrderRequest, OrderProduct, OrderSide, OrderType

    return BrokerOrderRequest(
        trading_symbol=symbol,
        symbol_token=token,
        exchange="NFO",
        side=OrderSide.BUY if side_buy else OrderSide.SELL,
        quantity=qty,
        price=price,
        trigger_price=trigger,
        order_type=OrderType.SL if trigger is not None else OrderType.LIMIT,
        product_type=OrderProduct.MIS,
        client_order_id=tag,
    )


def _status(adapter: Any, order_id: str):
    try:
        return adapter.fetch_live_order_status(order_id)
    except Exception as exc:
        logger.warning("Order status read failed for %s: %s", order_id, exc)
        return None


def cancel_and_read(adapter: Any, order: RestingOrder, wait_seconds: float = 3.0):
    """Cancel a resting order and return its final broker state (None if unknown)."""
    try:
        adapter.cancel_live_order(order.order_id, variety=order.variety)
    except TypeError:
        adapter.cancel_live_order(order.order_id)
    except Exception as exc:
        logger.error("Cancel of %s order %s failed: %s", order.kind, order.order_id, exc)
    if hasattr(adapter, "wait_for_order_final"):
        return adapter.wait_for_order_final(order.order_id, timeout_seconds=wait_seconds)
    return _status(adapter, order.order_id)


def is_done(final: Any) -> bool:
    """The broker will not change this order any more."""
    return final is not None and (
        getattr(final, "is_final", False) or final.order_status.value in ("FILLED", "REJECTED", "CANCELLED"))


def is_tracked(order_id: str) -> bool:
    with _STATE_LOCK:
        return order_id in _WATCH or any(o.order_id == order_id for o in _ORDERS.values())


def watch_cancel(order: RestingOrder) -> None:
    """The cancel of this order is not confirmed: keep cancelling until Angel One says it is over."""
    order.last_check = time.monotonic()
    with _STATE_LOCK:
        _WATCH[order.order_id] = order
    logger.error("Cancel of %s order %s (%s) not confirmed; trying again", order.kind, order.order_id, order.symbol)


def cancel_or_watch(adapter: Any, order: RestingOrder, wait_seconds: float = 3.0):
    """Cancel an order and return its last known state; an unconfirmed cancel stays watched."""
    final = cancel_and_read(adapter, order, wait_seconds)
    if not is_done(final):
        watch_cancel(order)
    return final


def _check_watched(user_id: str, adapter: Any) -> None:
    from app.execution import live_safety

    with _STATE_LOCK:
        orders = [o for o in _WATCH.values() if o.user_id == user_id]
    for order in orders:
        if time.monotonic() - order.last_check < CANCEL_RETRY_SECONDS:
            continue
        order.last_check = time.monotonic()
        st = _status(adapter, order.order_id)
        if not is_done(st):
            st = cancel_and_read(adapter, order, wait_seconds=0.0)
        if not is_done(st):
            continue
        with _STATE_LOCK:
            _WATCH.pop(order.order_id, None)
        logger.warning("Order %s is over: %s, filled %s", order.order_id, st.order_status.value, st.filled_quantity)
        if st.filled_quantity:
            _record(user_id, "live_cancel_too_late",
                    f"{order.symbol}: order {order.order_id} filled x{st.filled_quantity} before it could be cancelled; "
                    "the position is being checked.", "ERROR", order.symbol, {"order_id": order.order_id})
            live_safety.request_audit(user_id)


def _record(user_id: str, event: str, message: str, severity: str = "INFO", symbol: Optional[str] = None,
            details: Optional[dict] = None) -> None:
    from app.execution import live_alerts

    live_alerts.on_event(user_id, event, message, symbol)
    try:
        from app import db as app_db
        from app.audit.service import record_event

        with app_db.SessionLocal() as s:
            s.info["user_id"] = user_id
            record_event(s, category="live_execution", event=event, message=message, severity=severity,
                         instrument_identifier=symbol, details=details or {})
            s.commit()
    except Exception as exc:
        logger.warning("Could not record %s: %s", event, exc)


# ----------------------------------------------------------------- entry (stop-limit BUY)


def market_orders() -> bool:
    """BUY, target and stop loss are MARKET orders (nothing rests at the exchange)."""
    from app.core.config import get_settings

    return str(get_settings().live_order_type).strip().upper() != "LIMIT"


def _entry_block(user_id: str, symbol: str, side: str) -> Optional[str]:
    """No new LIVE risk after daily max loss / square-off / emergency, nor on a wrong contract."""
    try:
        from app import db as app_db
        from app.risk.guard import live_contract_block_reason, new_entry_block_reason

        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            return new_entry_block_reason(session, user_id) or live_contract_block_reason(user_id, symbol, side)
    except Exception as exc:
        return f"risk check failed: {exc}"


def _arm_entry(user_id: str, side: str, setup: Any) -> None:
    """MARKET style: keep the entry checks of a waiting setup fresh, for armed_check()."""
    from app.risk.guard import is_temporary_block

    known = _ARMED.get((user_id, side))
    if known is not None and known[0] == setup.setup_id and time.monotonic() - known[1] < ARM_EVERY_SECONDS:
        return
    block = _entry_block(user_id, setup.selected_contract_id, side)
    if is_temporary_block(block):
        return  # could not be checked right now: the last good answer stays valid until it is too old
    with _STATE_LOCK:
        _ARMED[(user_id, side)] = (setup.setup_id, time.monotonic(), block)


def armed_check(user_id: Optional[str], side: str, setup_id: str) -> tuple[bool, Optional[str]]:
    """(known, block reason) of the checks made moments ago for this setup."""
    with _STATE_LOCK:
        known = _ARMED.get((user_id or "", side))
    if known is None or known[0] != setup_id or time.monotonic() - known[1] > ARM_VALID_SECONDS:
        return False, None
    return True, known[2]


def _place_entry(user_id: str, side: str, engine: Any, reg: Any, adapter: Any) -> None:
    from app.execution.paper_bridge import _live_binding, _symbol_token
    from app.risk.guard import is_temporary_block

    setup = engine.setup
    symbol = setup.selected_contract_id
    if not symbol or setup.entry_trigger_level is None or user_id in _SUSPENDED:
        return
    block = _entry_block(user_id, symbol, side)
    if is_temporary_block(block):
        # e.g. the demat could not be read for a moment: ask again, the setup is still good.
        _RETRY_ENTRY_AT[(user_id, side)] = time.monotonic() + ENTRY_RETRY_SECONDS
        logger.warning("Resting BUY for %s waits: %s", symbol, block)
        return
    if block:
        with _STATE_LOCK:
            _FAILED_ENTRY[(user_id, side)] = setup.setup_id
        logger.warning("Resting BUY for %s not placed: %s", symbol, block)
        return
    binding = _live_binding(user_id, symbol, side)
    qty = max(1, int(binding.get("lots") or 1)) * int(binding.get("lot_size") or 65)
    trigger = tick_up(setup.entry_trigger_level)
    tag = f"{ENTRY_TAG}{side}{setup.setup_id[:8]}"
    req = _order_request(symbol, _symbol_token(symbol, binding), True, qty, trigger, trigger, tag)
    try:
        resp = reg.route_strategy_order(req)
    except Exception as exc:
        _audit_if_unknown(user_id, exc)
        with _STATE_LOCK:
            _FAILED_ENTRY[(user_id, side)] = setup.setup_id
        logger.error("Resting stop-limit BUY for %s not placed: %s", symbol, exc)
        _record(user_id, "live_entry_resting_failed", f"Stop-limit BUY {symbol} @ ₹{trigger} not placed: {exc}",
                "WARNING", symbol)
        return
    _put(RestingOrder("ENTRY", user_id, side, setup.setup_id, symbol, resp.order_id, trigger, qty,
                      "STOPLOSS", time.monotonic()))
    logger.warning("LIVE RESTING BUY: %s x%s stop-limit @ ₹%s (order %s)", symbol, qty, trigger, resp.order_id)
    _record(user_id, "live_entry_resting", f"Stop-limit BUY {qty} {symbol} @ ₹{trigger} resting (order {resp.order_id})",
            symbol=symbol, details={"order_id": resp.order_id, "trigger": str(trigger), "quantity": qty})
    _save_setup(user_id, setup)  # its SL / target are found again if the server restarts now


def _save_setup(user_id: str, setup: Any) -> None:
    try:
        from app import db as app_db
        from app.strategy.three_candle_service import persist_strategy_setup

        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            persist_strategy_setup(session, setup)
    except Exception as exc:
        logger.warning("Setup %s not saved: %s", setup.setup_id, exc)


def _close_saved_setup(user_id: str, setup_id: str, why: str) -> None:
    """The setup saved with a resting BUY is over: never leave it waiting in the database."""
    if not setup_id:
        return
    try:
        from sqlalchemy import select

        from app import db as app_db
        from app.strategy.models import StrategySetupRecord

        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            rec = session.scalar(select(StrategySetupRecord).where(StrategySetupRecord.setup_id == setup_id))
            if rec is not None and rec.state == "WAITING_FOR_THIRD_CANDLE_BREAKOUT":
                rec.state, rec.invalidation_reason = "EXPIRED", why[:200]
                session.commit()
    except Exception as exc:
        logger.warning("Setup %s not closed in the database: %s", setup_id, exc)


def _audit_if_unknown(user_id: str, exc: Exception) -> None:
    """placeOrder was sent but its answer was lost: the order book check finds the order if it exists."""
    from app.broker.base import OrderOutcomeUnknown
    from app.execution import live_safety

    if isinstance(exc, OrderOutcomeUnknown):
        live_safety.request_audit(user_id)


def take_entry(user_id: str, side: str, setup_id: str) -> Optional[RestingOrder]:
    """The resting BUY for this setup, handed to the entry path (waits for an in-flight placement)."""
    with key_lock(user_id, side):
        order = get(user_id, side, "ENTRY")
        if order is not None and order.setup_id == setup_id:
            return _pop(user_id, side, "ENTRY")
        return None


def _cancel_entry(user_id: str, side: str, order: RestingOrder, reg: Any, adapter: Any, why: str) -> None:
    final = cancel_or_watch(adapter, order)
    _pop(user_id, side, "ENTRY")
    _close_saved_setup(user_id, order.setup_id, why)
    if not is_done(final):
        return  # still being cancelled; if it fills meanwhile the order book check handles the position
    filled = int(getattr(final, "filled_quantity", 0) or 0) if final is not None else 0
    logger.warning("Resting BUY %s cancelled (%s); filled before cancel: %s", order.order_id, why, filled)
    if filled > 0:
        # It filled in the same instant it was cancelled, for a setup the algo no longer trades:
        # never leave an unmanaged position. Sell it at market and report it.
        try:
            from app.execution.paper_bridge import _live_binding, _symbol_token

            binding = _live_binding(user_id, order.symbol, side)
            req = _order_request(order.symbol, _symbol_token(order.symbol, binding), False, filled,
                                 Decimal("0"), None, f"EXIT{side}{order.setup_id[:8]}")
            from app.broker.base import OrderType

            req.order_type = OrderType.MARKET
            reg.route_strategy_order(req)
            _record(user_id, "live_entry_stray_fill_closed",
                    f"Stop-limit BUY {order.symbol} filled x{filled} while being cancelled ({why}); sold at market.",
                    "ERROR", order.symbol, {"order_id": order.order_id})
        except Exception as exc:
            _record(user_id, "live_entry_stray_fill_open",
                    f"Stop-limit BUY {order.symbol} filled x{filled} while being cancelled ({why}); "
                    f"automatic SELL failed: {exc}. Trying again.", "ERROR", order.symbol)
            from app.execution import live_safety

            live_safety.request_audit(user_id)


# ----------------------------------------------------------------- target (limit SELL)


def place_target(user_id: str, side: str, setup: Any, symbol: str, quantity: int) -> Optional[RestingOrder]:
    """LIMIT style: rest a LIMIT SELL at the target right after the BUY fills. Returns it, or None if not
    placed. MARKET style: nothing rests, a tick at the target sells at market."""
    if market_orders():
        return None
    reg, adapter = _live_route(user_id)
    if reg is None or setup.target_level is None or quantity <= 0:
        return None
    from app.execution.paper_bridge import _live_binding, _symbol_token

    binding = _live_binding(user_id, symbol, side)
    price = tick_up(setup.target_level)
    tag = f"{TARGET_TAG}{side}{setup.setup_id[:8]}"
    with key_lock(user_id, side):
        try:
            resp = reg.route_strategy_order(
                _order_request(symbol, _symbol_token(symbol, binding), False, quantity, price, None, tag))
        except Exception as exc:
            _audit_if_unknown(user_id, exc)
            logger.error("Target LIMIT SELL for %s not placed: %s", symbol, exc)
            _record(user_id, "live_target_resting_failed",
                    f"Target LIMIT SELL {symbol} @ ₹{price} not placed: {exc}. Target will exit at market.",
                    "WARNING", symbol)
            return None
        order = RestingOrder("TARGET", user_id, side, setup.setup_id, symbol, resp.order_id, price, quantity,
                             "NORMAL", time.monotonic())
        _put(order)
    logger.warning("LIVE RESTING TARGET: %s x%s limit @ ₹%s (order %s)", symbol, quantity, price, resp.order_id)
    _record(user_id, "live_target_resting", f"Target LIMIT SELL {quantity} {symbol} @ ₹{price} resting (order {resp.order_id})",
            symbol=symbol, details={"order_id": resp.order_id, "price": str(price), "quantity": quantity})
    return order


def settle_target_before_exit(user_id: str, side: str, adapter: Any, exit_reason: str):
    """Before any live exit: resolve the resting target order. Returns (order, final_state) or (None, None).

    TARGET exit: give the resting limit a moment to fill (it is at or below the touched price).
    Any other exit (SL, square-off, max loss, manual): cancel it first, so the position is never sold twice.
    """
    order = _pop(user_id, side, "TARGET")
    if order is None or adapter is None:
        return None, None
    final = None
    if exit_reason == "TARGET" and hasattr(adapter, "wait_for_order_final"):
        final = adapter.wait_for_order_final(order.order_id, timeout_seconds=4.0)
    from app.broker.base import OrderStatus

    if final is None or final.order_status != OrderStatus.FILLED:
        # A stop loss does not wait long for the confirmation: an unconfirmed cancel stays watched.
        final = cancel_or_watch(adapter, order, wait_seconds=EXIT_CANCEL_WAIT_SECONDS) or final
    return order, final


# ----------------------------------------------------------------- reconciler


def wake() -> None:
    _ensure_thread()
    _WAKE.set()


def ensure_running() -> None:
    """Start the reconciler if it is not running (e.g. a position restored after a restart)."""
    if AUTO_RECONCILE:
        _ensure_thread()


def forget_user(user_id: str) -> None:
    """Drop everything remembered about a user's orders; the next pass reads the order book again."""
    from app.execution import live_safety

    live_safety.forget_user(user_id)
    with _STATE_LOCK:
        _SCANNED.discard(user_id)
        for store in (_ORDERS, _ARMED):
            for key in [k for k in store if k[0] == user_id]:
                store.pop(key, None)
        for oid in [o.order_id for o in _WATCH.values() if o.user_id == user_id]:
            _WATCH.pop(oid, None)


def suspend(user_id: str) -> None:
    """LIVE is about to be switched off: cancel the resting BUYs first and place no new ones."""
    _SUSPENDED.add(user_id)
    reg, adapter = _live_route(user_id)
    if reg is None:
        return
    for side in ("CE", "PE"):
        with key_lock(user_id, side):
            order = get(user_id, side, "ENTRY")
            if order is not None:
                _cancel_entry(user_id, side, order, reg, adapter, "LIVE mode switched off")


def unsuspend(user_id: str) -> None:
    _SUSPENDED.discard(user_id)


def _ensure_thread() -> None:
    global _THREAD
    with _STATE_LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return
        _THREAD = threading.Thread(target=_loop, name="live-resting-orders", daemon=True)
        _THREAD.start()


def _loop() -> None:
    while True:
        _WAKE.wait(RECONCILE_INTERVAL_SECONDS)
        _WAKE.clear()
        if not AUTO_RECONCILE:
            continue
        try:
            reconcile_once()
        except Exception:
            logger.exception("Resting order reconcile failed")


def _wants_entry(engine: Any, side_on: bool) -> bool:
    from app.strategy.three_candle_engine import ThreeCandleState

    s = engine.setup
    return bool(
        side_on
        and s.data_feed_valid
        and not s.has_active_position
        and s.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
        and s.entry_trigger_level is not None
        and s.selected_contract_id
    )


def reconcile_once() -> None:
    from app.strategy import user_strategy_registry as usr

    # Paused users too: an order or position of theirs is still real.
    with usr._REGISTRY_LOCK:
        contexts = {
            uid: (dict(engines), {s: dict(m) for s, m in usr._user_contract_bindings.get(uid, {}).items()})
            for uid, engines in usr._user_side_engines.items() if uid != "__default__"
        }
    with _STATE_LOCK:
        tracked = {k[0] for k in _ORDERS} | {o.user_id for o in _WATCH.values()}
    for user_id in set(contexts) | tracked:
        reg, adapter = _live_route(user_id)
        if reg is None:
            continue
        engines, bindings = contexts.get(user_id, ({}, {}))
        try:
            _reconcile_user(user_id, engines, bindings, reg, adapter)
        except Exception:
            logger.exception("Resting order reconcile failed for %s", user_id)


def _reconcile_user(user_id: str, engines: dict, bindings: dict, reg: Any, adapter: Any) -> None:
    from app.execution import live_safety
    from app.strategy.algo_state import enabled_sides

    # Prices first: a position without live ticks must not wait for the slower checks below.
    for side, engine in engines.items():
        live_safety.rest_price_guard(user_id, side, engine, bindings.get(side, {}), adapter)
        live_safety.watch_quotes(user_id, side, engine, bindings.get(side, {}), adapter)
        live_safety.read_quantity_ahead(user_id, side, engine, adapter)
    _check_watched(user_id, adapter)
    if live_safety.audit_due(user_id) and live_safety.audit(user_id, engines, reg, adapter):
        _SCANNED.add(user_id)
    sides = enabled_sides(user_id)
    for side in ("CE", "PE"):
        engine = engines.get(side)
        filled = _reconcile_entry(user_id, side, engine, sides.get(side, True), reg, adapter)
        if filled is not None:
            _take_fill(user_id, side, engine, filled[0], filled[1], adapter)
        _reconcile_target(user_id, side, engine, adapter)
        _check_assumed(user_id, side, engine, adapter)
        if engine is not None:
            live_safety.check_demat(user_id, side, engine, adapter)


def _reconcile_entry(user_id: str, side: str, engine: Any, side_on: bool, reg: Any, adapter: Any):
    """Place / cancel / check the resting BUY. Returns (order, state) when the exchange filled it."""
    from app.strategy.three_candle_engine import ThreeCandleState

    with key_lock(user_id, side):
        order = get(user_id, side, "ENTRY")
        wants = engine is not None and _wants_entry(engine, side_on)
        if order is not None:
            in_use = engine is not None and engine.setup.setup_id == order.setup_id and engine.setup.state in (
                ThreeCandleState.ENTRY_TRIGGERED, ThreeCandleState.ORDER_PENDING)
            same = wants and engine.setup.setup_id == order.setup_id and tick_up(
                engine.setup.entry_trigger_level) == order.price
            if not same and not in_use:
                _cancel_entry(user_id, side, order, reg, adapter, "setup no longer waiting for breakout")
                order = None
            elif same:
                last = engine.setup.last_tick_price
                touched = last is not None and last >= order.price
                every = min(0.4, STATUS_CHECK_DELAY_SECONDS) if touched else STATUS_CHECK_DELAY_SECONDS
                if time.monotonic() - max(order.placed_at, order.last_check) >= every:
                    order.last_check = time.monotonic()
                    st = _status(adapter, order.order_id)
                    if st is not None and st.filled_quantity:
                        # Filled at C2 high although our ticks never went above it: a real position.
                        order.partial_checks += 1
                        if st.order_status.value == "FILLED" or is_done(st) or order.partial_checks >= 3:
                            return order, st
                    elif st is not None and st.order_status.value in ("REJECTED", "CANCELLED"):
                        # e.g. exchange refused a trigger below the last price: the entry path will
                        # use a LIMIT BUY at C2 high instead.
                        _pop(user_id, side, "ENTRY")
                        with _STATE_LOCK:
                            _FAILED_ENTRY[(user_id, side)] = order.setup_id
                        _record(user_id, "live_entry_resting_failed",
                                f"Stop-limit BUY {order.symbol} @ ₹{order.price} {st.order_status.value.lower()}: "
                                f"{st.status_message}", "WARNING", order.symbol)
                        order = None
        if wants and order is None and market_orders():
            _arm_entry(user_id, side, engine.setup)
        elif wants and order is None and user_id in _SCANNED:
            with _STATE_LOCK:
                failed = _FAILED_ENTRY.get((user_id, side)) == engine.setup.setup_id
            if not failed and time.monotonic() >= _RETRY_ENTRY_AT.get((user_id, side), 0.0):
                _place_entry(user_id, side, engine, reg, adapter)
    return None


def _take_fill(user_id: str, side: str, engine: Any, order: RestingOrder, st: Any, adapter: Any) -> None:
    """The exchange filled the resting BUY before the engine saw a breakout: open the position now,
    with the setup's own SL and target."""
    from app import db as app_db
    from app.execution import live_safety
    from app.execution.paper_bridge import _get_exec_lock, _save_live
    from app.strategy.three_candle_engine import ThreeCandleState

    lock = _get_exec_lock(user_id, side)
    if not lock.acquire(timeout=5.0):
        return  # next pass
    try:
        s = engine.setup
        if s.setup_id != order.setup_id or s.has_active_position or s.state not in (
                ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT, ThreeCandleState.ENTRY_TRIGGERED):
            return
        with key_lock(user_id, side):
            if get(user_id, side, "ENTRY") is not order:
                return  # the breakout path took it
            _pop(user_id, side, "ENTRY")
        if not is_done(st):
            st = cancel_or_watch(adapter, order) or st
        filled = int(st.filled_quantity)
        avg = Decimal(str(st.average_fill_price or order.price))
        s.c3_breakout_triggered = True
        engine.record_entry_order_submitted(order.order_id)
        engine.record_entry_fill(avg, filled)
        live_safety.note_fill(s)
        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            _save_live(session, s, event="live_order_filled",
                       message=f"Live BUY filled at its trigger price: {order.symbol} x{filled} @ ₹{avg}", symbol=order.symbol,
                       details={"order_id": order.order_id, "filled_quantity": filled, "average_price": str(avg),
                                "stop_loss": str(s.stop_loss_level), "target": str(s.target_level)})
        logger.warning("LIVE BUY FILLED on touch: %s x%s @ ₹%s", order.symbol, filled, avg)
        place_target(user_id, side, s, order.symbol, filled)
    finally:
        lock.release()


def _reconcile_target(user_id: str, side: str, engine: Any, adapter: Any) -> None:
    tgt = get(user_id, side, "TARGET")
    if tgt is None:
        return
    held = engine is not None and engine.setup.has_active_position
    if held and engine.setup.setup_id == tgt.setup_id and engine.setup.state.value != "EXIT_ORDER_PENDING" \
            and time.monotonic() - tgt.placed_at >= TARGET_CHECK_SECONDS:
        tgt.placed_at = time.monotonic()
        st = _status(adapter, tgt.order_id)
        if st is not None and st.order_status.value == "FILLED":
            # Target filled at the exchange even though our ticks never showed it: close the position.
            with key_lock(user_id, side):
                popped = _pop(user_id, side, "TARGET")
            if popped is not None:
                from app.execution.paper_bridge import record_live_target_fill

                record_live_target_fill(user_id, side, popped, st)
            return
        if st is not None and st.order_status.value in ("REJECTED", "CANCELLED"):
            with key_lock(user_id, side):
                _pop(user_id, side, "TARGET")
            _record(user_id, "live_target_resting_failed",
                    f"Target LIMIT SELL {tgt.symbol} @ ₹{tgt.price} {st.order_status.value.lower()}: {st.status_message}. "
                    "Target will exit at market.", "WARNING", tgt.symbol)
            return
    if not held or engine.setup.setup_id != tgt.setup_id:
        # Target order whose position is gone (closed some other way): cancel it.
        with key_lock(user_id, side):
            popped = _pop(user_id, side, "TARGET")
        if popped is not None:
            cancel_or_watch(adapter, popped)


def assume_filled(user_id: str, side: str, setup: Any, symbol: str, order_id: str, price: Decimal, quantity: int,
                  variety: str) -> None:
    """Angel One did not say whether a BUY filled: keep asking until it does."""
    _put(RestingOrder("ASSUMED", user_id, side, setup.setup_id, symbol, order_id, price, quantity, variety,
                      time.monotonic()))
    ensure_running()


def _check_assumed(user_id: str, side: str, engine: Any, adapter: Any) -> None:
    from app import db as app_db
    from app.execution import live_safety
    from app.execution.paper_bridge import _get_exec_lock, _save_live
    from app.strategy.three_candle_engine import ThreeCandleState

    order = get(user_id, side, "ASSUMED")
    if order is None or time.monotonic() - order.last_check < CANCEL_RETRY_SECONDS:
        return
    order.last_check = time.monotonic()
    s = engine.setup if engine is not None else None
    if s is None or s.setup_id != order.setup_id or not s.has_active_position:
        _pop(user_id, side, "ASSUMED")
        return
    st = _status(adapter, order.order_id)
    if st is None:
        return
    if not is_done(st):
        st = cancel_and_read(adapter, order, wait_seconds=0.0)
        if not is_done(st):
            return
    lock = _get_exec_lock(user_id, side)
    if not lock.acquire(blocking=False):
        return
    try:
        if engine.setup is not s or s.state != ThreeCandleState.POSITION_OPEN:
            return
        _pop(user_id, side, "ASSUMED")
        filled = int(st.filled_quantity)
        if filled:
            s.entry_quantity = filled
            s.option_entry_avg_price = Decimal(str(st.average_fill_price or order.price))
            live_safety.note_fill(s)
            message, event, severity = f"Live BUY confirmed: {order.symbol} x{filled}", "live_order_filled", "INFO"
        else:
            s.has_active_position = False
            s.state = ThreeCandleState.INVALIDATED
            s.invalidation_reason = s.status_message = f"Live BUY {order.symbol} was not filled ({st.status_message})"[:250]
            message, event, severity = s.status_message, "live_order_rejected", "ERROR"
        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            _save_live(session, s, event=event, severity=severity, message=message, symbol=order.symbol,
                       details={"order_id": order.order_id})
        if filled:
            place_target(user_id, side, s, order.symbol, filled)
    finally:
        lock.release()
