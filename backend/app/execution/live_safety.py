"""LIVE safety net: what Angel One actually holds is compared with what the algo believes.

The strategy path (paper_bridge / live_resting) handles the normal flow. This module catches what
can go wrong around it, always from the broker's own order book and positions:

  * a BUY the algo sent but lost track of (server restart, database error, failed cancel, lost
    placeOrder reply) is given back its SL / target, or sold when its setup is no longer valid;
  * an algo order still open that nobody tracks is cancelled;
  * a position closed or reduced by hand in the Angel One app: the resting target is cancelled
    (or resized), so it can never open a short position;
  * an open position whose live ticks stop is watched with Angel One REST prices.

Only orders carrying the algo's own tags are touched; the user's manual orders never are.
Nothing here runs in PAPER mode.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

logger = logging.getLogger(__name__)

AUDIT_SECONDS = 15.0            # order book scan per LIVE user (order book: 1 request / second)
AUDIT_RETRY_SECONDS = 3.0       # after a failed scan or when something suspicious was reported
RECHECK_SECONDS = 1.1           # second look before acting on a stray position
DEMAT_CHECK_SECONDS = 10.0      # demat quantity of an open position
YOUNG_FILL_SECONDS = 20.0       # Angel One's position book can lag this long behind a fill
STALE_TICK_SECONDS = 4.0        # no tick of the held strike for this long: ask REST
REST_PRICE_SECONDS = 1.0
QUOTE_SECONDS = 1.0             # an open position's price is also asked for, besides the live ticks
QUOTE_RETRY_SECONDS = 5.0       # after Angel One refused or did not answer
QUOTE_MAX_AGE_SECONDS = 5.0     # an older quote says nothing about now
QUANTITY_EVERY_SECONDS = 2.0    # near the target / stop loss: how often the demat quantity is read ahead
QUANTITY_VALID_SECONDS = 3.0    # a SELL trusts that reading this long, counted from when it was asked
QUANTITY_WAIT_SECONDS = 1.0     # a reading still on its way: a new one would have to wait as long
NEAR_LEVEL = Decimal("0.03")    # "near" = within 3% of the price (at least 1 rupee)

_TAG = re.compile(r"^(ALGOE|ALGOT|ALGO|EXIT)(CE|PE)([0-9a-fA-F-]{4,8})")
_DONE = {"complete", "rejected", "cancelled"}

_LOCK = threading.Lock()
_NEXT_AUDIT: dict[str, float] = {}
_FILLED_AT: dict[str, float] = {}          # setup_id -> monotonic time the algo recorded the BUY fill
_UNKNOWN_SELL: set[str] = set()            # setup_id: a SELL may be on its way, its result is unknown
_REJECTED_SELL: set[str] = set()           # setup_id: Angel One refused a SELL
_DEMAT_AT: dict[tuple[str, str], float] = {}
_DEMAT_SHORT: dict[tuple[str, str], int] = {}   # checks in a row that saw less than the algo holds
_REST_AT: dict[tuple[str, str], float] = {}
_REST_BUSY: set[tuple[str, str]] = set()
_QUOTES: dict[tuple[str, str], Any] = {}  # (user, leg) with a running quote watch -> its adapter
_EVENT_AT: dict[str, float] = {}
_QUANTITY: dict[tuple[str, str], "QuantityRead"] = {}


def reset() -> None:
    """Tests only."""
    with _LOCK:
        for store in (_NEXT_AUDIT, _FILLED_AT, _DEMAT_AT, _DEMAT_SHORT, _REST_AT, _EVENT_AT, _QUANTITY):
            store.clear()
        for s in (_UNKNOWN_SELL, _REJECTED_SELL, _REST_BUSY):
            s.clear()


def forget_user(user_id: str) -> None:
    with _LOCK:
        _NEXT_AUDIT.pop(user_id, None)
        for store in (_DEMAT_AT, _DEMAT_SHORT, _REST_AT, _QUANTITY):
            for key in [k for k in store if k[0] == user_id]:
                store.pop(key, None)


def request_audit(user_id: Optional[str]) -> None:
    """Something may have been lost: look at the order book on the next reconciler pass."""
    if user_id:
        with _LOCK:
            _NEXT_AUDIT[user_id] = 0.0
        from app.execution import live_resting

        live_resting.wake()


def note_fill(setup: Any) -> None:
    with _LOCK:
        _FILLED_AT[setup.setup_id] = time.monotonic()


def just_filled(setup: Any) -> bool:
    with _LOCK:
        at = _FILLED_AT.get(setup.setup_id)
    return at is not None and time.monotonic() - at < YOUNG_FILL_SECONDS


def note_sell(setup: Any, outcome: str) -> None:
    """outcome: "unknown" | "rejected" | "done"."""
    with _LOCK:
        _UNKNOWN_SELL.discard(setup.setup_id)
        _REJECTED_SELL.discard(setup.setup_id)
        if outcome == "unknown":
            _UNKNOWN_SELL.add(setup.setup_id)
        elif outcome == "rejected":
            _REJECTED_SELL.add(setup.setup_id)


def sell_unknown(setup: Any) -> bool:
    with _LOCK:
        return setup.setup_id in _UNKNOWN_SELL


def sell_rejected(setup: Any) -> bool:
    with _LOCK:
        return setup.setup_id in _REJECTED_SELL


# ----------------------------------------------------------------- order book


@dataclass
class BookRow:
    order_id: str
    symbol: str
    buy: bool
    status: str
    filled: int
    quantity: int
    average: Optional[Decimal]
    price: Decimal
    variety: str
    at: Optional[datetime]
    kind: str = ""        # ALGOE (stop-limit BUY) / ALGO (limit BUY) / ALGOT (target) / EXIT / "" (manual)
    leg: str = ""         # CE / PE
    setup: str = ""       # first characters of the setup id

    @property
    def open(self) -> bool:
        return self.status not in _DONE


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value or "0"))
    except Exception:
        return Decimal("0")


def read_book(adapter: Any, user_id: Optional[str] = None) -> Optional[list[BookRow]]:
    """Today's orders, or None when Angel One's order book cannot be read. With user_id the book is
    also kept for the LIVE history."""
    if adapter is None or not hasattr(adapter, "fetch_order_book"):
        return None
    try:
        res = adapter.fetch_order_book()
        err = adapter._reply_error(res) if hasattr(adapter, "_reply_error") else None
    except Exception as exc:
        logger.warning("Order book unreadable: %s", exc)
        return None
    if err:
        logger.warning("Order book unreadable: %s", err)
        return None
    if user_id:
        from app.live_account import history

        raw = (res or {}).get("data") or []
        history.add_details(user_id, raw, adapter)
        history.save_orders(user_id, raw)
    rows: list[BookRow] = []
    for r in (res or {}).get("data") or []:
        m = _TAG.match(str(r.get("ordertag") or ""))
        avg = _dec(r.get("averageprice"))
        rows.append(BookRow(
            order_id=str(r.get("orderid") or ""),
            symbol=str(r.get("tradingsymbol") or ""),
            buy=str(r.get("transactiontype") or "").upper() == "BUY",
            status=str(r.get("orderstatus") or r.get("status") or "").strip().lower(),
            filled=int(_dec(r.get("filledshares"))),
            quantity=int(_dec(r.get("quantity"))),
            average=avg if avg > 0 else None,
            price=_dec(r.get("price")),
            variety=str(r.get("variety") or "NORMAL"),
            at=adapter._order_book_time(r) if hasattr(adapter, "_order_book_time") else None,
            kind=m.group(1) if m else "", leg=m.group(2) if m else "", setup=m.group(3) if m else "",
        ))
        if hasattr(adapter, "_remember_unique_id"):
            adapter._remember_unique_id(r)
    return rows


def _same_setup(row: BookRow, setup_id: str) -> bool:
    return bool(row.setup) and str(setup_id).startswith(row.setup)


@dataclass
class SetupFills:
    bought: int
    sold: int                 # by the algo's own SELL orders of this setup
    manual_sold: int          # by untagged SELL orders of the same contract
    open_sells: list[BookRow]

    @property
    def remaining(self) -> int:
        return self.bought - self.sold


def setup_fills(rows: list[BookRow], setup_id: str, symbol: str) -> SetupFills:
    mine = [r for r in rows if r.symbol == symbol and _same_setup(r, setup_id)]
    return SetupFills(
        bought=sum(r.filled for r in mine if r.buy),
        sold=sum(r.filled for r in mine if not r.buy),
        manual_sold=sum(r.filled for r in rows if r.symbol == symbol and not r.buy and not r.kind),
        open_sells=[r for r in mine if not r.buy and r.open],
    )


def average_sell_price(rows: Optional[list[BookRow]], symbol: str) -> Optional[Decimal]:
    sells = [r for r in rows or [] if r.symbol == symbol and not r.buy and r.filled and r.average]
    return sells[-1].average if sells else None


def cancel_open_targets(adapter: Any, user_id: str, leg: str, setup_id: str, symbol: str) -> None:
    """Cancel every open target SELL of this contract that memory lost (restart), before a market SELL."""
    from app.execution import live_resting

    for row in read_book(adapter) or []:
        if row.symbol == symbol and row.open and row.kind == "ALGOT":
            live_resting.cancel_or_watch(adapter, live_resting.RestingOrder(
                "TARGET", user_id, leg, setup_id, symbol, row.order_id, row.price, row.quantity, row.variety,
                time.monotonic(), True))


# ----------------------------------------------------------------- audit


def _event(user_id: str, event: str, message: str, severity: str, symbol: str, every: float = 0.0, **details) -> None:
    from app.execution.live_resting import _record

    if every:
        key = f"{user_id}|{event}|{symbol}"
        with _LOCK:
            last = _EVENT_AT.get(key)
            if last is not None and time.monotonic() - last < every:
                return
            _EVENT_AT[key] = time.monotonic()
    logger.warning("%s: %s", event, message)
    _record(user_id, event, message, severity, symbol, details)


def _tracking(engine: Any, symbol: str) -> bool:
    return bool(engine is not None and engine.setup.has_active_position
                and engine.setup.selected_contract_id == symbol)


def audit_due(user_id: str) -> bool:
    with _LOCK:
        return time.monotonic() >= _NEXT_AUDIT.get(user_id, 0.0)


def audit(user_id: str, engines: dict, reg: Any, adapter: Any) -> bool:
    """Compare the order book with the algo's state. Returns False when the book could not be read
    (it is then tried again soon; nothing is ever assumed)."""
    rows = read_book(adapter, user_id)
    with _LOCK:
        _NEXT_AUDIT[user_id] = time.monotonic() + (AUDIT_RETRY_SECONDS if rows is None else AUDIT_SECONDS)
    if rows is None:
        return False
    for leg in ("CE", "PE"):
        mine = [r for r in rows if r.leg == leg]
        if not mine and not (engines.get(leg) and engines[leg].setup.has_active_position):
            continue
        engine = engines.get(leg)
        _settle_open_orders(user_id, leg, engine, adapter, mine)
        _confirm_restored(user_id, leg, engine, adapter, rows)
        for symbol in dict.fromkeys(r.symbol for r in mine if r.buy and r.filled):
            if _tracking(engine, symbol):
                _fill_missing_quantity(engine, rows, symbol)
            elif _stray_quantity(rows, symbol) > 0 and not _busy(user_id, leg, engine, symbol):
                _recover(user_id, leg, engine, reg, adapter, symbol)
    return True


def _busy(user_id: str, leg: str, engine: Any, symbol: str) -> bool:
    """The normal path is still working on this leg's BUY; its result will be recorded there."""
    from app.execution import live_resting
    from app.execution.live_state import buy_in_flight

    if engine is not None and buy_in_flight(engine.setup):
        return True
    entry = live_resting.get(user_id, leg, "ENTRY")
    return entry is not None and entry.symbol == symbol


def _stray_quantity(rows: list[BookRow], symbol: str) -> int:
    """Quantity the algo bought of this contract and nobody (algo or user) sold again."""
    if any(r.symbol == symbol and not r.buy and r.open and r.kind == "EXIT" for r in rows):
        return 0  # a SELL for it is still working
    bought = sum(r.filled for r in rows if r.symbol == symbol and r.buy and r.kind)
    return bought - sum(r.filled for r in rows if r.symbol == symbol and not r.buy)


def _confirm_restored(user_id: str, leg: str, engine: Any, adapter: Any, rows: list[BookRow]) -> None:
    """A position read back from the database after a restart: compare it once with Angel One.
    Still held: put its target back. Sold or never filled meanwhile: close it in the algo."""
    from app import db as app_db
    from app.execution import live_resting
    from app.execution.live_state import is_real_position
    from app.execution.paper_bridge import _broker_net_qty, _get_exec_lock, _save_live
    from app.strategy.three_candle_engine import ThreeCandleState

    s = engine.setup if engine is not None else None
    if s is None or s.state != ThreeCandleState.POSITION_OPEN or not is_real_position(s):
        return
    with _LOCK:
        if s.setup_id in _FILLED_AT:
            return
    if live_resting.get(user_id, leg, "ASSUMED") is not None:
        return
    symbol = s.selected_contract_id
    lock = _get_exec_lock(user_id, leg)
    if not lock.acquire(blocking=False):
        return
    try:
        if engine.setup is not s or s.state != ThreeCandleState.POSITION_OPEN:
            return
        fills = setup_fills(rows, s.setup_id, symbol)
        remaining = fills.remaining - fills.manual_sold
        if remaining <= 0:
            held = _broker_net_qty(adapter, symbol)
            if held is None or held > 0:
                return  # not clear: SL / target keep watching it, looked at again next time
            if fills.bought:
                engine.record_exit_order_submitted("DEMAT_FLAT")
                engine.record_exit_fill(average_sell_price(rows, symbol) or s.option_entry_avg_price or Decimal("0"))
                message = f"{symbol}: position was closed at Angel One while the server restarted."
            else:
                s.has_active_position = False
                s.state = ThreeCandleState.INVALIDATED
                message = s.invalidation_reason = s.status_message = (
                    f"{symbol}: the BUY of the restored setup is not in the demat; nothing to protect.")
            with app_db.SessionLocal() as session:
                session.info["user_id"] = user_id
                _save_live(session, s, event="live_position_not_in_demat", severity="WARNING", message=message,
                           symbol=symbol)
            return
        s.entry_quantity = remaining
        with _LOCK:
            _FILLED_AT[s.setup_id] = time.monotonic() - YOUNG_FILL_SECONDS
        wants_target = live_resting.get(user_id, leg, "TARGET") is None and not any(
            r.open and r.kind in ("ALGOT", "EXIT") for r in fills.open_sells)
    finally:
        lock.release()
    if wants_target:
        live_resting.place_target(user_id, leg, s, symbol, remaining)


def _fill_missing_quantity(engine: Any, rows: list[BookRow], symbol: str) -> None:
    """The bought quantity is not saved in the database: after a restart it comes from the order book."""
    s = engine.setup
    if s.entry_quantity:
        return
    fills = setup_fills(rows, s.setup_id, symbol)
    if fills.remaining > 0:
        s.entry_quantity = fills.remaining


def _settle_open_orders(user_id: str, leg: str, engine: Any, adapter: Any, mine: list[BookRow]) -> None:
    """Open tagged orders nobody tracks: adopt the target of an open position, cancel the rest."""
    from app.execution import live_resting
    from app.execution.live_state import buy_in_flight
    from app.execution.paper_bridge import _get_exec_lock

    if not any(r.open for r in mine):
        return
    lock = _get_exec_lock(user_id, leg)
    if not lock.acquire(blocking=False):
        return  # an order of this leg is being placed or confirmed right now
    try:
        for row in mine:
            if not row.open or live_resting.is_tracked(row.order_id):
                continue
            s = engine.setup if engine is not None else None
            if s is not None and row.order_id in (str(s.order_id or ""), str(s.exit_order_id or "")) and (
                    buy_in_flight(s) or s.state.value == "EXIT_ORDER_PENDING"):
                continue
            if row.kind == "EXIT":
                continue  # a SELL already on its way only helps
            order = live_resting.RestingOrder(
                "TARGET" if row.kind == "ALGOT" else "ENTRY", user_id, leg, "", row.symbol, row.order_id,
                row.price, row.quantity, row.variety, time.monotonic(), True)
            if row.kind == "ALGOT" and not live_resting.market_orders() and _tracking(engine, row.symbol) \
                    and live_resting.get(user_id, leg, "TARGET") is None:
                order.setup_id = s.setup_id
                live_resting._put(order)
                logger.warning("Target order %s adopted for %s", row.order_id, row.symbol)
                continue
            live_resting.cancel_or_watch(adapter, order)
            _event(user_id, "live_orphan_order_cancelled",
                   f"Left-over algo order {row.order_id} ({row.symbol}) cancelled.", "WARNING", row.symbol,
                   order_id=row.order_id)
    finally:
        lock.release()


def _recover(user_id: str, leg: str, engine: Any, reg: Any, adapter: Any, symbol: str) -> None:
    """A BUY of the algo is in the demat but the algo does not know it: protect it or sell it."""
    from app.execution import live_resting
    from app.execution.paper_bridge import _broker_net_qty, _get_exec_lock

    lock = _get_exec_lock(user_id, leg)
    if not lock.acquire(timeout=2.0):
        return
    adopted = None
    try:
        time.sleep(RECHECK_SECONDS)  # an order that just finished must be visible in this second look
        rows = read_book(adapter)
        if rows is None or _tracking(engine, symbol) or _busy(user_id, leg, engine, symbol):
            return
        quantity = _stray_quantity(rows, symbol)
        held = _broker_net_qty(adapter, symbol)
        if quantity <= 0 or not held or held <= 0:
            return  # sold meanwhile, or the demat does not (yet) show it: looked at again next time
        quantity = min(quantity, held)
        buys = [r for r in rows if r.symbol == symbol and r.buy and r.kind and r.filled]
        buy = buys[-1]
        if engine is not None and not engine.setup.has_active_position:
            adopted = _adopt(user_id, leg, engine, buy, quantity)
        if adopted is None:
            _sell_stray(user_id, leg, reg, symbol, quantity, buy)
    finally:
        lock.release()
    if adopted is not None:
        live_resting.place_target(user_id, leg, adopted, symbol, quantity)


def _adopt(user_id: str, leg: str, engine: Any, buy: BookRow, quantity: int) -> Optional[Any]:
    """Give the position its own setup (SL / target) back. None when that setup cannot be used."""
    from sqlalchemy import select

    from app import db as app_db
    from app.strategy import user_strategy_registry as usr
    from app.strategy.models import StrategySetupRecord
    from app.strategy.three_candle_engine import ThreeCandleState
    from app.strategy.three_candle_service import persist_strategy_setup, setup_from_record

    setup = engine.setup if str(engine.setup.setup_id).startswith(buy.setup) else None
    try:
        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            if setup is None:
                record = session.scalar(
                    select(StrategySetupRecord)
                    .where(StrategySetupRecord.setup_id.like(f"{buy.setup}%"))
                    .order_by(StrategySetupRecord.created_at.desc()).limit(1))
                setup = setup_from_record(record) if record is not None else None
    except Exception as exc:
        logger.warning("Setup of stray BUY %s could not be read: %s", buy.order_id, exc)
        return None
    if setup is None or setup.stop_loss_level is None or setup.target_level is None:
        return None
    if buy.at is not None and setup.c3_timestamp is not None \
            and buy.at > setup.c3_timestamp + timedelta(minutes=5, seconds=2):
        return None  # filled after Candle 3 ended: not a trade of this strategy

    setup.user_id = user_id
    setup.data_feed_valid = engine.setup.data_feed_valid
    setup.selected_contract_id = setup.instrument_id = buy.symbol
    setup.c3_breakout_triggered = True
    setup.invalidation_reason = None
    setup.exit_order_id = None
    engine.setup = setup
    engine.instrument_id = buy.symbol
    engine.record_entry_order_submitted(buy.order_id)
    engine.record_entry_fill(buy.average or buy.price, quantity)
    note_fill(setup)

    try:
        from app.market_data.angel_one_feed import MODE_LTP, angel_one_feed
        from app.options.live_market_service import live_option_service

        inst = live_option_service.get_instrument_by_symbol(buy.symbol) or {}
        with usr._REGISTRY_LOCK:
            meta = dict(usr._user_contract_bindings.setdefault(user_id, {}).get(leg, {}))
            if meta.get("symbol") != buy.symbol and inst.get("token"):
                meta.update(symbol=buy.symbol, token=str(inst["token"]), strike=inst.get("strike"),
                            expiry_date=inst.get("expiry_date"))
                usr._user_contract_bindings[user_id][leg] = meta
        if meta.get("token"):
            angel_one_feed.subscribe(str(meta["token"]), exchange_type=2, mode=MODE_LTP)
    except Exception as exc:
        logger.warning("Recovered position %s: contract binding not updated: %s", buy.symbol, exc)
    try:
        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            persist_strategy_setup(session, setup)
    except Exception as exc:
        logger.warning("Recovered position %s not saved: %s", buy.symbol, exc)
    _event(user_id, "live_position_recovered",
           f"Live BUY {buy.symbol} x{quantity} (order {buy.order_id}) was in the demat without the algo knowing; "
           f"SL ₹{setup.stop_loss_level} and target ₹{setup.target_level} protect it again.",
           "WARNING", buy.symbol, order_id=buy.order_id)
    assert setup.state == ThreeCandleState.POSITION_OPEN
    return setup


def sell_now(reg: Any, user_id: str, leg: str, symbol: str, quantity: int, setup_tag: str) -> str:
    """MARKET SELL of a position without a usable setup. Returns the broker's order id."""
    from app.broker.base import OrderType
    from app.execution.live_resting import _order_request
    from app.execution.paper_bridge import _live_binding, _symbol_token

    req = _order_request(symbol, _symbol_token(symbol, _live_binding(user_id, symbol, leg)), False, quantity,
                         Decimal("0"), None, f"EXIT{leg}{setup_tag}")
    req.order_type = OrderType.MARKET
    return reg.route_strategy_order(req).order_id


def _sell_stray(user_id: str, leg: str, reg: Any, symbol: str, quantity: int, buy: BookRow) -> None:
    try:
        order_id = sell_now(reg, user_id, leg, symbol, quantity, buy.setup)
        _event(user_id, "live_entry_stray_fill_closed",
               f"Live BUY {symbol} x{quantity} (order {buy.order_id}) had no valid setup any more; sold at market "
               f"(order {order_id}).", "ERROR", symbol, order_id=buy.order_id)
    except Exception as exc:
        _event(user_id, "live_entry_stray_fill_open",
               f"Live BUY {symbol} x{quantity} (order {buy.order_id}) has no valid setup and could not be sold: {exc}. "
               "Trying again; check the Angel One app.", "ERROR", symbol, every=120.0, order_id=buy.order_id)


# ----------------------------------------------------------------- open position: demat and price


def check_demat(user_id: str, leg: str, engine: Any, adapter: Any) -> None:
    """Did the user close (part of) the position in the Angel One app? Then the target must go."""
    from app.execution import live_resting
    from app.execution.live_state import is_real_position
    from app.execution.paper_bridge import _broker_net_qty, _get_exec_lock, _save_live
    from app import db as app_db

    s = engine.setup
    key = (user_id, leg)
    if s.state.value != "POSITION_OPEN" or not is_real_position(s) or not s.entry_quantity or just_filled(s):
        return
    if time.monotonic() - _DEMAT_AT.get(key, 0.0) < DEMAT_CHECK_SECONDS:
        return
    _DEMAT_AT[key] = time.monotonic()
    symbol = s.selected_contract_id
    held = _broker_net_qty(adapter, symbol)
    if held is None:
        return
    if held >= s.entry_quantity:
        _DEMAT_SHORT.pop(key, None)
        return
    _DEMAT_SHORT[key] = _DEMAT_SHORT.get(key, 0) + 1
    if _DEMAT_SHORT[key] < 2:  # one odd answer is not enough
        _DEMAT_AT[key] = time.monotonic() - DEMAT_CHECK_SECONDS + 2 * RECHECK_SECONDS
        return
    _DEMAT_SHORT.pop(key, None)

    lock = _get_exec_lock(user_id, leg)
    if not lock.acquire(blocking=False):
        return
    resize: Optional[int] = None
    try:
        if engine.setup is not s or s.state.value != "POSITION_OPEN" or not s.entry_quantity:
            return
        target = live_resting.get(user_id, leg, "TARGET")
        if target is not None:
            st = live_resting._status(adapter, target.order_id)
            if st is None or st.filled_quantity:
                return  # the target itself sold it: recorded by the target check
            live_resting._pop(user_id, leg, "TARGET")
            final = live_resting.cancel_or_watch(adapter, target)
            if final is not None and final.filled_quantity:
                live_resting._put(target)
                return
        if held > 0:
            s.entry_quantity = resize = held
            message = f"{symbol}: part of the position was sold outside the algo; it now protects {held} qty."
            price = None
        else:
            price = average_sell_price(read_book(adapter), symbol) or s.option_live_premium \
                or s.option_entry_avg_price or Decimal("0")
            engine.record_exit_order_submitted("DEMAT_FLAT")
            engine.record_exit_fill(Decimal(str(price)))
            message = f"{symbol}: closed outside the algo (demat quantity 0); target order cancelled."
        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            _save_live(session, s, event="live_position_closed_outside", severity="WARNING", message=message,
                       symbol=symbol, details={"held": held})
        logger.warning(message)
    finally:
        lock.release()
    if resize:
        live_resting.place_target(user_id, leg, s, symbol, resize)


@dataclass
class QuantityRead:
    """The demat quantity of an open position, asked before its target / stop loss is hit."""
    setup_id: str
    symbol: str
    asked_at: float
    done: threading.Event
    held: Optional[int] = None


def _near_exit_level(s: Any) -> bool:
    price = s.last_tick_price or s.option_live_premium
    if not price:
        return False
    near = max(Decimal("1"), Decimal(str(price)) * NEAR_LEVEL)
    return bool(
        (s.stop_loss_level is not None and price - s.stop_loss_level <= near)
        or (s.target_level is not None and s.target_level - price <= near)
    )


def read_quantity_ahead(user_id: str, leg: str, engine: Any, adapter: Any) -> None:
    """The price is near the target / stop loss: read the demat quantity now, in the background, so the
    SELL can go out the moment the level is hit (see ready_quantity)."""
    from app.execution import live_resting
    from app.execution.live_state import is_real_position
    from app.execution.paper_bridge import _broker_net_qty

    s = engine.setup
    if s.state.value != "POSITION_OPEN" or not is_real_position(s) or not s.entry_quantity or not s.selected_contract_id:
        return
    if not _near_exit_level(s) or live_resting.get(user_id, leg, "TARGET") is not None:
        return
    now = time.monotonic()
    with _LOCK:
        last = _QUANTITY.get((user_id, leg))
        if last is not None and last.setup_id == s.setup_id and now - last.asked_at < QUANTITY_EVERY_SECONDS:
            return
        read = QuantityRead(s.setup_id, str(s.selected_contract_id), now, threading.Event())
        _QUANTITY[(user_id, leg)] = read

    def _run() -> None:
        try:
            read.held = _broker_net_qty(adapter, read.symbol)
        finally:
            read.done.set()

    threading.Thread(target=_run, name=f"quantity-ahead-{leg}", daemon=True).start()


def ready_quantity(user_id: str, leg: str, setup: Any, expected: int, adapter: Any = None) -> Optional[int]:
    """The quantity read ahead for this position, for one target / stop loss SELL. None = ask Angel One
    now: nothing was read, it is too old, less than the algo bought is left, or an earlier SELL of this
    position was refused or is unknown."""
    if sell_unknown(setup) or sell_rejected(setup):
        return None
    with _LOCK:
        read = _QUANTITY.pop((user_id, leg), None)
    if read is None or read.setup_id != setup.setup_id or read.symbol != str(setup.selected_contract_id):
        return None
    if time.monotonic() - read.asked_at > QUANTITY_VALID_SECONDS:
        return None
    if not read.done.is_set():
        recent = getattr(adapter, "has_recent_positions", None)
        if recent is not None and recent():
            return None  # someone else's reply of the last second is there already: quicker than waiting
        if not read.done.wait(QUANTITY_WAIT_SECONDS):
            return None
    if time.monotonic() - read.asked_at > QUANTITY_VALID_SECONDS or read.held is None or read.held < expected:
        return None
    return read.held


def _price_for(levels: list[tuple[Decimal, int]], quantity: int) -> Optional[Decimal]:
    """The price up to which the waiting orders together take `quantity`. None: not enough of them."""
    total = 0
    for price, waiting in levels:
        total += waiting
        if total >= quantity:
            return price
    return None


def _level_reached(setup: Any, price: Decimal) -> bool:
    return bool((setup.stop_loss_level is not None and price < setup.stop_loss_level)
                or (setup.target_level is not None and price >= setup.target_level))


def exit_price(user_id: Optional[str], leg: str, setup: Any, last_price: Decimal, book: Any) -> Decimal:
    """The price the engine checks a LIVE position's stop loss and target with.

    Angel One does not send every trade. When the last price has reached no level, the waiting orders
    may still show it: buyers for the whole quantity at the target or above (a market SELL gets that
    price), or sellers for the whole quantity below the stop loss (the market is under it already).
    In every other case, and always for PAPER, it is the last price."""
    try:
        if not book or setup.state.value != "POSITION_OPEN" or _level_reached(setup, last_price):
            return last_price
        from app.execution import live_resting
        from app.execution.live_state import is_live_now, is_real_position

        if not is_real_position(setup) or not is_live_now(user_id):
            return last_price
        quantity = max(1, int(setup.entry_quantity or 1))
        buyers, sellers = _price_for(book[0], quantity), _price_for(book[1], quantity)
        if setup.stop_loss_level is not None and sellers is not None and sellers < setup.stop_loss_level:
            found, what = sellers, f"sellers at ₹{sellers}, below the stop loss ₹{setup.stop_loss_level}"
        elif (setup.target_level is not None and buyers is not None and buyers >= setup.target_level
              and live_resting.get(user_id, leg, "TARGET") is None):
            found, what = buyers, f"buyers at ₹{buyers}, target ₹{setup.target_level}"
        else:
            return last_price
        _note_quote_exit(user_id, setup, f"{what} (last price ₹{last_price})")
        return found
    except Exception:
        logger.exception("Buyers / sellers of %s not usable", getattr(setup, "selected_contract_id", None))
        return last_price


def _note_quote_exit(user_id: Optional[str], setup: Any, what: str) -> None:
    symbol = str(setup.selected_contract_id)
    threading.Thread(target=_event, args=(user_id, "live_exit_seen_in_quote", f"{symbol}: {what}.", "INFO", symbol),
                     kwargs={"every": 5.0}, name="quote-exit-log", daemon=True).start()


def _tick_age(token: str) -> Optional[float]:
    from app.market_data.angel_one_feed import angel_one_feed

    last = None if angel_one_feed.simulated else angel_one_feed.last_tick_at_by_token.get(token)
    if last is None:
        return None
    last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - last).total_seconds()


def watch_quotes(user_id: str, leg: str, engine: Any, meta: dict, adapter: Any) -> None:
    """A LIVE position is open: besides the live ticks, ask Angel One for its price once a second, on a
    thread of its own that ends with the position. While no ticks come at all, rest_price_guard asks."""
    from app.execution.live_state import is_real_position

    token = str(meta.get("token") or "")
    if (engine.setup.state.value != "POSITION_OPEN" or not is_real_position(engine.setup)
            or not token or token in ("None", "SIM_OPT") or not hasattr(adapter, "fetch_quote")):
        return
    key = (user_id, leg)
    with _LOCK:
        running = key in _QUOTES
        _QUOTES[key] = adapter  # a new Angel One login is used at once
    if not running:
        threading.Thread(target=_quote_loop, args=(key, engine, token, engine.setup.setup_id),
                         name=f"quote-{leg}", daemon=True).start()


def _quote_loop(key: tuple[str, str], engine: Any, token: str, setup_id: str) -> None:
    from app.execution.live_lease import live_lease
    from app.execution.live_state import is_live_now
    from app.market_data.routes import _in_market_session

    user_id, leg = key
    since = datetime.now(timezone.utc)
    try:
        while True:
            s = engine.setup
            if s.setup_id != setup_id or s.state.value != "POSITION_OPEN" or not is_live_now(user_id):
                return
            started = time.monotonic()
            with _LOCK:
                adapter = _QUOTES.get(key)
                # Angel One allows 5000 quotes an hour per account: two open legs take turns.
                pause = QUOTE_SECONDS * max(1, sum(1 for k in _QUOTES if k[0] == user_id))
            if adapter is None:
                return
            age = _tick_age(token)
            if (age is not None and age < STALE_TICK_SECONDS and live_lease.is_owner()
                    and _in_market_session(datetime.now(timezone.utc))):
                try:
                    _check_quote(user_id, leg, engine, token, adapter, setup_id, since)
                except Exception as exc:
                    logger.warning("Quote of %s failed: %s", s.selected_contract_id, exc)
                    pause = QUOTE_RETRY_SECONDS
            time.sleep(max(0.05, pause - (time.monotonic() - started)))
    finally:
        with _LOCK:
            _QUOTES.pop(key, None)


def _check_quote(user_id: str, leg: str, engine: Any, token: str, adapter: Any, setup_id: str,
                 since: datetime) -> None:
    from app.execution.paper_bridge import handle_strategy_signals
    from app.live_account.service import _parse_broker_time
    from app.market_data.angel_one_feed import LiveTick, angel_one_feed

    res = adapter.fetch_quote(mode="FULL", exchange="NFO", token=token)
    fetched = ((res or {}).get("data") or {}).get("fetched") or []
    if not fetched:
        raise ValueError((res or {}).get("message") or "no price in the reply")
    quote = fetched[0]
    price, at = _dec(quote.get("ltp")), _parse_broker_time(quote.get("exchFeedTime"))
    now = datetime.now(timezone.utc)
    # Only a quote of now, and never one from before the position was open.
    if price <= 0 or at is None or at < since or (now - at).total_seconds() > QUOTE_MAX_AGE_SECONDS:
        return
    depth = quote.get("depth") or {}
    buyers, sellers = (
        [(_dec(x.get("price")), int(x.get("quantity") or 0)) for x in depth.get(name) or [] if _dec(x.get("price")) > 0]
        for name in ("buy", "sell"))
    buyers.sort(reverse=True)
    sellers.sort()
    book = None if buyers and sellers and buyers[0][0] >= sellers[0][0] else (buyers, sellers)

    def _apply() -> None:
        s = engine.setup
        if s.setup_id != setup_id or s.state.value != "POSITION_OPEN":
            return
        seen = exit_price(user_id, leg, s, price, book)
        if not _level_reached(s, seen):
            return  # nothing reached: the engine keeps the live tick's price
        if seen == price:
            _note_quote_exit(user_id, s, f"price ₹{price} asked from Angel One, stop loss ₹{s.stop_loss_level}, "
                                         f"target ₹{s.target_level}")
        try:
            engine.process_tick(seen, now, is_option_tick=False)
            handle_strategy_signals(engine, LiveTick(token=token, exchange_type=2, last_traded_price=seen,
                                                     exchange_timestamp=now), user_id=user_id, side=leg, background=True)
        except Exception:
            logger.exception("Exit of %s from a quote failed", s.selected_contract_id)

    # On the tick thread, so a quote and a tick never act on the position at the same moment.
    angel_one_feed.call_in_feed_thread(_apply)


def rest_price_guard(user_id: str, leg: str, engine: Any, meta: dict, adapter: Any) -> None:
    """The held strike sends no ticks (feed down or silent): feed the engine Angel One's REST price,
    so SL / target / square-off keep working. Runs in the background, once per second at most."""
    from app.execution.live_state import is_real_position
    from app.market_data.routes import _in_market_session

    s = engine.setup
    token = str(meta.get("token") or "")
    if not is_real_position(s) or not token or token in ("None", "SIM_OPT") or not hasattr(adapter, "fetch_quote"):
        return
    now = datetime.now(timezone.utc)
    if not _in_market_session(now):
        return
    age = _tick_age(token)
    if age is not None and age < STALE_TICK_SECONDS:
        return
    key = (user_id, leg)
    with _LOCK:
        if key in _REST_BUSY or time.monotonic() - _REST_AT.get(key, 0.0) < REST_PRICE_SECONDS:
            return
        _REST_BUSY.add(key)
        _REST_AT[key] = time.monotonic()

    def _run() -> None:
        try:
            _rest_tick(user_id, leg, engine, token, adapter)
        except Exception as exc:
            logger.warning("REST price for %s failed: %s", s.selected_contract_id, exc)
        finally:
            with _LOCK:
                _REST_BUSY.discard(key)

    threading.Thread(target=_run, name=f"rest-price-{leg}", daemon=True).start()


def _rest_tick(user_id: str, leg: str, engine: Any, token: str, adapter: Any) -> None:
    from app.execution.paper_bridge import handle_strategy_signals
    from app.market_data.angel_one_feed import LiveTick

    res = adapter.fetch_quote(mode="LTP", exchange="NFO", token=token)
    fetched = ((res or {}).get("data") or {}).get("fetched") or []
    price = _dec(fetched[0].get("ltp")) if fetched else Decimal("0")
    if price <= 0 or not engine.setup.has_active_position:
        return
    _event(user_id, "live_price_from_rest",
           f"No live tick for {engine.setup.selected_contract_id}: SL / target are watched with Angel One REST prices.",
           "WARNING", str(engine.setup.selected_contract_id), every=300.0)
    now = datetime.now(timezone.utc)
    engine.setup.option_live_premium = price
    engine.process_tick(price, now, is_option_tick=False)
    tick = LiveTick(token=token, exchange_type=2, last_traded_price=price, best_bid=price, best_ask=price,
                    volume=0, exchange_timestamp=now)
    handle_strategy_signals(engine, tick, user_id=user_id, side=leg, background=False)
