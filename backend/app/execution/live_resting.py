"""LIVE exact-price orders resting at Angel One for the CE / PE strategy legs.

Goal: no worse fill than the strategy's own levels.

  Entry  : as soon as a setup is valid (WAITING_FOR_THIRD_CANDLE_BREAKOUT), a STOP-LIMIT BUY rests at
           the exchange with trigger = limit = C2 high. It fills at C2 high or better, or not at all
           if the price jumps past it (the setup is then reported as missed, never bought higher).
  Target : as soon as the BUY fills, a LIMIT SELL rests at the target (rounded up to the 0.05 tick),
           so it fills at the target or better.
  Stop   : unchanged SL-M behaviour (the user's choice): when the SL breaks, a MARKET SELL goes out,
           after the resting target order is cancelled so the position can never be sold twice.

A background reconciler places / cancels the entry order from the engine's state (so Pause,
expiry, invalidation, strike change, CE/PE switch-off and square-off all cancel it), and on its
first pass per user it cancels or adopts tagged orders left behind by a server restart.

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
_OPEN_STATUSES = {"open", "open pending", "trigger pending", "validation pending", "put order req received", "modify pending"}


def tick_up(price: Decimal) -> Decimal:
    return (Decimal(str(price)) / TICK).to_integral_value(rounding=ROUND_CEILING) * TICK


def tick_down(price: Decimal) -> Decimal:
    return (Decimal(str(price)) / TICK).to_integral_value(rounding=ROUND_FLOOR) * TICK


@dataclass
class RestingOrder:
    kind: str            # "ENTRY" or "TARGET"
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


_ORDERS: dict[tuple[str, str, str], RestingOrder] = {}
_FAILED_ENTRY: dict[tuple[str, str], str] = {}  # (user, side) -> setup_id whose resting BUY failed
_KEY_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_STATE_LOCK = threading.Lock()
_SCANNED: set[str] = set()
_WAKE = threading.Event()
_THREAD: Optional[threading.Thread] = None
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
    with _STATE_LOCK:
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

    with broker_registry._REGISTRY_LOCK:
        reg = broker_registry._user_broker_registries.get(user_id)
    if reg is None or not reg.is_live_trading_enabled():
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


def _record(user_id: str, event: str, message: str, severity: str = "INFO", symbol: Optional[str] = None,
            details: Optional[dict] = None) -> None:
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


def _place_entry(user_id: str, side: str, engine: Any, reg: Any, adapter: Any) -> None:
    from app.execution.paper_bridge import _live_binding, _symbol_token

    setup = engine.setup
    symbol = setup.selected_contract_id
    if not symbol or setup.entry_trigger_level is None:
        return
    # Same rule as the entry path: no new LIVE risk after daily max loss / square-off / emergency.
    try:
        from app import db as app_db
        from app.risk.guard import new_entry_block_reason

        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            block = new_entry_block_reason(session, user_id)
    except Exception as exc:
        block = f"risk check failed: {exc}"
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


def take_entry(user_id: str, side: str, setup_id: str) -> Optional[RestingOrder]:
    """The resting BUY for this setup, handed to the entry path (waits for an in-flight placement)."""
    with key_lock(user_id, side):
        order = get(user_id, side, "ENTRY")
        if order is not None and order.setup_id == setup_id:
            return _pop(user_id, side, "ENTRY")
        return None


def _cancel_entry(user_id: str, side: str, order: RestingOrder, reg: Any, adapter: Any, why: str) -> None:
    final = cancel_and_read(adapter, order)
    _pop(user_id, side, "ENTRY")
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
                    f"automatic SELL failed: {exc}. Close it in Angel One.", "ERROR", order.symbol)


# ----------------------------------------------------------------- target (limit SELL)


def place_target(user_id: str, side: str, setup: Any, symbol: str, quantity: int) -> Optional[RestingOrder]:
    """Rest a LIMIT SELL at the target right after the BUY fills. Returns it, or None if not placed."""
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
        final = cancel_and_read(adapter, order) or final
    return order, final


# ----------------------------------------------------------------- reconciler


def wake() -> None:
    _ensure_thread()
    _WAKE.set()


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
    from app.strategy.algo_state import enabled_sides
    from app.strategy.three_candle_engine import ThreeCandleState
    from app.strategy.user_strategy_registry import get_active_dual_engine_contexts

    contexts = {uid: engines for uid, engines, _b in get_active_dual_engine_contexts()}
    with _STATE_LOCK:
        tracked = {k[0] for k in _ORDERS}
    for user_id in set(contexts) | tracked:
        reg, adapter = _live_route(user_id)
        engines = contexts.get(user_id, {})
        if reg is None:
            continue
        if user_id not in _SCANNED:
            _SCANNED.add(user_id)
            _adopt_or_cancel_orphans(user_id, engines, adapter)
        sides = enabled_sides(user_id)
        for side in ("CE", "PE"):
            engine = engines.get(side)
            with key_lock(user_id, side):
                order = get(user_id, side, "ENTRY")
                wants = engine is not None and _wants_entry(engine, sides.get(side, True))
                if order is not None:
                    in_use = engine is not None and engine.setup.setup_id == order.setup_id and engine.setup.state in (
                        ThreeCandleState.ENTRY_TRIGGERED, ThreeCandleState.ORDER_PENDING)
                    same = wants and engine.setup.setup_id == order.setup_id and tick_up(
                        engine.setup.entry_trigger_level) == order.price
                    if not same and not in_use:
                        _cancel_entry(user_id, side, order, reg, adapter, "setup no longer waiting for breakout")
                        order = None
                    elif not order.checked and time.monotonic() - order.placed_at >= STATUS_CHECK_DELAY_SECONDS:
                        order.checked = True
                        st = _status(adapter, order.order_id)
                        if st is not None and st.order_status.value in ("REJECTED", "CANCELLED") and not st.filled_quantity:
                            # e.g. exchange refused a trigger below the last price: the entry path will
                            # use a LIMIT BUY at C2 high instead.
                            _pop(user_id, side, "ENTRY")
                            with _STATE_LOCK:
                                _FAILED_ENTRY[(user_id, side)] = order.setup_id
                            _record(user_id, "live_entry_resting_failed",
                                    f"Stop-limit BUY {order.symbol} @ ₹{order.price} {st.order_status.value.lower()}: "
                                    f"{st.status_message}", "WARNING", order.symbol)
                            order = None
                if wants and order is None:
                    with _STATE_LOCK:
                        failed = _FAILED_ENTRY.get((user_id, side)) == engine.setup.setup_id
                    if not failed:
                        _place_entry(user_id, side, engine, reg, adapter)
            # Target filled at the exchange even though our ticks never showed it: close the position.
            tgt = get(user_id, side, "TARGET")
            if tgt is not None and engine is not None and engine.setup.has_active_position \
                    and time.monotonic() - tgt.placed_at >= TARGET_CHECK_SECONDS:
                tgt.placed_at = time.monotonic()
                st = _status(adapter, tgt.order_id)
                if st is not None and st.order_status.value == "FILLED":
                    with key_lock(user_id, side):
                        popped = _pop(user_id, side, "TARGET")
                    if popped is not None:
                        from app.execution.paper_bridge import record_live_target_fill

                        record_live_target_fill(user_id, side, popped, st)
                    tgt = None
            # Target order whose position is gone (closed some other way): cancel it.
            if tgt is not None and (engine is None or not engine.setup.has_active_position
                                    or engine.setup.setup_id != tgt.setup_id):
                with key_lock(user_id, side):
                    if _pop(user_id, side, "TARGET") is not None:
                        cancel_and_read(adapter, tgt)


def _adopt_or_cancel_orphans(user_id: str, engines: dict, adapter: Any) -> None:
    """After a restart: tagged algo orders still open at Angel One are cancelled, or the target adopted."""
    try:
        res = adapter.fetch_order_book()
    except Exception as exc:
        logger.warning("Orphan order scan failed for %s: %s", user_id, exc)
        return
    for row in (res or {}).get("data") or []:
        tag = str(row.get("ordertag") or "")
        status = str(row.get("orderstatus") or row.get("status") or "").strip().lower()
        if not (tag.startswith(ENTRY_TAG) or tag.startswith(TARGET_TAG)) or status not in _OPEN_STATUSES:
            continue
        side = tag[len(ENTRY_TAG):len(ENTRY_TAG) + 2]
        order_id = str(row.get("orderid"))
        symbol = str(row.get("tradingsymbol") or "")
        engine = engines.get(side)
        if tag.startswith(TARGET_TAG) and engine is not None and engine.setup.has_active_position \
                and engine.setup.selected_contract_id == symbol:
            _put(RestingOrder("TARGET", user_id, side, engine.setup.setup_id, symbol, order_id,
                              Decimal(str(row.get("price") or "0")), int(float(row.get("quantity") or 0)),
                              str(row.get("variety") or "NORMAL"), time.monotonic(), True))
            continue
        order = RestingOrder("ENTRY" if tag.startswith(ENTRY_TAG) else "TARGET", user_id, side, "", symbol, order_id,
                             Decimal(str(row.get("price") or "0")), int(float(row.get("quantity") or 0)),
                             str(row.get("variety") or "NORMAL"), time.monotonic(), True)
        cancel_and_read(adapter, order)
        _record(user_id, "live_orphan_order_cancelled", f"Left-over algo order {order_id} ({symbol}) cancelled after restart.",
                "WARNING", symbol, {"order_id": order_id, "tag": tag})
