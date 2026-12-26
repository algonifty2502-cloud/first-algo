"""LIVE order history: Angel One only serves today's order book, so each day's book is kept here.

Trades are worked out from the stored orders: every algo setup (its order tag) is one trade, and the
user's own orders are paired per contract, so two trades on the same strike stay two rows. Charges
are the same statutory estimate the paper ledger uses (brokerage ₹20 per executed order, STT, exchange,
SEBI, stamp duty, GST); the exact amounts are in Angel One's contract note.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, func, select
from sqlalchemy.orm import Mapped, mapped_column

from app import db as app_db
from app.db import Base, TenantScopedMixin

logger = logging.getLogger(__name__)

SAVE_EVERY_SECONDS = 20.0
_KEEP = ("orderid", "uniqueorderid", "tradingsymbol", "symboltoken", "transactiontype", "ordertype", "producttype",
         "exchange", "variety", "ordertag", "quantity", "filledshares", "averageprice", "price", "triggerprice",
         "orderstatus", "status", "text", "updatetime", "exchtime", "exit_reason", "nifty_at", "nifty_exact")
_LOCK = threading.Lock()
_SAVED: dict[tuple[str, str], tuple[int, float]] = {}   # (user, day) -> (content hash, when)
_EXIT_REASON: dict[str, str] = {}                       # order id -> why the algo sold
_NIFTY_AT: dict[str, tuple[str, bool]] = {}             # order id -> (NIFTY then, exact tick?)
_LOOKED_UP: set[str] = set()                            # order ids already searched in the database
_FILLING: set[str] = set()                              # users whose missing NIFTY prices are being read
_FILL_AT: dict[str, float] = {}
FILL_EVERY_SECONDS = 60.0


class LiveOrderBookRecord(TenantScopedMixin, Base):
    """One user's Angel One order book of one trading day."""

    __tablename__ = "live_order_books"
    __table_args__ = (UniqueConstraint("user_id", "day", name="uq_live_order_book_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    rows_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(),
                                                 onupdate=func.now())


def reset() -> None:
    """Tests only."""
    with _LOCK:
        for store in (_SAVED, _EXIT_REASON, _NIFTY_AT, _LOOKED_UP, _FILLING, _FILL_AT):
            store.clear()


def note_exit(order_id: Any, reason: str) -> None:
    with _LOCK:
        if len(_EXIT_REASON) > 2000:
            _EXIT_REASON.clear()
        _EXIT_REASON[str(order_id)] = reason


def _at(row: dict[str, Any]) -> Optional[datetime]:
    from app.live_account.service import _parse_broker_time

    return _parse_broker_time(row.get("updatetime")) or _parse_broker_time(row.get("exchtime"))


def _day_of(row: dict[str, Any]) -> str:
    from app.live_account.service import IST, today_ist

    at = _at(row)
    return at.astimezone(IST).date().isoformat() if at else today_ist()


# ------------------------------------------------------------------ what Angel One does not tell


def _known_from_database(user_id: str, rows: list[dict[str, Any]]) -> None:
    """After a restart: details kept with the stored book, and the algo's exit reasons from its log."""
    from app.audit.models import SystemLogRecord

    ids = {str(r.get("orderid")) for r in rows} - _LOOKED_UP
    if not ids:
        return
    days = {_day_of(r) for r in rows}
    for day in days:
        for o in stored_days(user_id, day).get(day, []):
            oid = str(o.get("orderid"))
            if o.get("nifty_at"):
                _NIFTY_AT.setdefault(oid, (str(o["nifty_at"]), bool(o.get("nifty_exact"))))
            if o.get("exit_reason"):
                _EXIT_REASON.setdefault(oid, str(o["exit_reason"]))
    try:
        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            logs = session.scalars(select(SystemLogRecord).where(
                SystemLogRecord.user_id == user_id, SystemLogRecord.event == "live_exit_submitted",
                SystemLogRecord.instrument_identifier.in_({str(r.get("tradingsymbol")) for r in rows})))
            for log in logs:
                d = log.details or {}
                if str(d.get("order_id")) in ids and d.get("exit_reason"):
                    _EXIT_REASON.setdefault(str(d["order_id"]), str(d["exit_reason"]))
        with _LOCK:
            _LOOKED_UP.update(ids)
    except Exception as exc:
        logger.warning("LIVE exit reasons not readable for %s: %s", user_id, exc)


def add_details(user_id: Optional[str], rows: list[dict[str, Any]], adapter: Any = None) -> None:
    """Add to each order why the algo sold and where NIFTY was at that moment (in place)."""
    from app.market_data import nifty_history

    if not user_id or not rows:
        return
    _known_from_database(user_id, rows)
    missing: list[tuple[str, datetime]] = []
    for r in rows:
        oid = str(r.get("orderid") or "")
        if oid in _EXIT_REASON:
            r["exit_reason"] = _EXIT_REASON[oid]
        at = _at(r)
        if at is None:
            continue
        if oid not in _NIFTY_AT or not _NIFTY_AT[oid][1]:
            exact = nifty_history.seen_at(at)
            if exact is not None:
                _NIFTY_AT[oid] = (str(exact), True)
        if oid in _NIFTY_AT:
            r["nifty_at"], r["nifty_exact"] = _NIFTY_AT[oid]
        else:
            missing.append((oid, at))
    if missing:
        _fill_missing(user_id, missing, adapter)


def _fill_missing(user_id: str, missing: list[tuple[str, datetime]], adapter: Any) -> None:
    """Read the missing NIFTY prices from candles, off the request, at most once a minute."""
    with _LOCK:
        if user_id in _FILLING or time.monotonic() - _FILL_AT.get(user_id, -1e9) < FILL_EVERY_SECONDS:
            return
        _FILLING.add(user_id)
        _FILL_AT[user_id] = time.monotonic()

    def _run() -> None:
        from app.market_data import nifty_history

        try:
            for day in {at.astimezone(nifty_history.IST).date() for _o, at in missing}:
                todo = [(o, at) for o, at in missing if at.astimezone(nifty_history.IST).date() == day]
                bars = nifty_history.minute_bars(adapter, min(a for _o, a in todo), max(a for _o, a in todo))
                for oid, at in todo:
                    price = nifty_history.from_minutes(bars, at) or nifty_history.from_stored_candle(at)
                    if price is not None:
                        _NIFTY_AT.setdefault(oid, (str(price), False))
        finally:
            with _LOCK:
                _FILLING.discard(user_id)

    if app_db.engine.dialect.name == "sqlite":
        _run()
    else:
        threading.Thread(target=_run, name="live-order-nifty", daemon=True).start()


# ------------------------------------------------------------------ saving


def save_orders(user_id: Optional[str], rows: Optional[list[dict[str, Any]]]) -> None:
    """Keep the order book just read. Cheap when nothing changed; never raises."""
    if not user_id or not rows:
        return
    by_day: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        kept = {k: r[k] for k in _KEEP if r.get(k) not in (None, "")}
        reason = _EXIT_REASON.get(str(r.get("orderid") or ""))
        if reason:
            kept["exit_reason"] = reason
        by_day.setdefault(_day_of(r), []).append(kept)
    due: dict[str, list[dict[str, Any]]] = {}
    now = time.monotonic()
    with _LOCK:
        for day, items in by_day.items():
            digest = hash(json.dumps(items, sort_keys=True, default=str))
            last = _SAVED.get((user_id, day))
            if last is not None and (last[0] == digest or now - last[1] < SAVE_EVERY_SECONDS):
                continue
            _SAVED[(user_id, day)] = (digest, now)
            due[day] = items
    if not due:
        return
    if app_db.engine.dialect.name == "sqlite":
        _write(user_id, due)
    else:
        threading.Thread(target=_write, args=(user_id, due), name="live-order-history", daemon=True).start()


def _write(user_id: str, due: dict[str, list[dict[str, Any]]]) -> None:
    try:
        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            for day, items in due.items():
                rec = session.scalar(select(LiveOrderBookRecord).where(LiveOrderBookRecord.day == day))
                merged = {str(o.get("orderid")): o for o in json.loads(rec.rows_json)} if rec is not None else {}
                for o in items:
                    old = merged.get(str(o.get("orderid")), {})
                    for k in ("exit_reason", "nifty_at", "nifty_exact"):
                        if old.get(k) and not o.get(k):
                            o = {**o, k: old[k]}  # known before a restart
                    merged[str(o.get("orderid"))] = o
                text = json.dumps(list(merged.values()), default=str)
                if rec is None:
                    session.add(LiveOrderBookRecord(user_id=user_id, day=day, rows_json=text))
                else:
                    rec.rows_json = text
            session.commit()
    except Exception as exc:
        logger.warning("LIVE order history not saved for %s: %s", user_id, exc)
        with _LOCK:
            for day in due:
                _SAVED.pop((user_id, day), None)  # try again on the next read


def stored_days(user_id: Optional[str], day: Optional[str] = None, limit_days: int = 370) -> dict[str, list[dict[str, Any]]]:
    """{day: raw orders}, newest day first."""
    if not user_id:
        return {}
    stmt = select(LiveOrderBookRecord).where(LiveOrderBookRecord.user_id == user_id)
    if day:
        stmt = stmt.where(LiveOrderBookRecord.day == day)
    try:
        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            recs = list(session.scalars(stmt.order_by(LiveOrderBookRecord.day.desc()).limit(limit_days)))
            return {r.day: json.loads(r.rows_json) for r in recs}
    except Exception as exc:
        logger.warning("LIVE order history not readable for %s: %s", user_id, exc)
        return {}


# ------------------------------------------------------------------ trades


@dataclass
class _Trade:
    key: str
    symbol: str
    algo: bool
    buys: list[tuple[int, Decimal, datetime, str]] = field(default_factory=list)   # qty, price, time, order id
    sells: list[tuple[int, Decimal, datetime, str]] = field(default_factory=list)
    reason: Optional[str] = None

    def qty(self, side: str) -> int:
        return sum(x[0] for x in getattr(self, side))

    @property
    def open_quantity(self) -> int:
        return self.qty("buys") - self.qty("sells")


def _average(fills: list[tuple[int, Decimal, datetime, str]]) -> Decimal:
    total = sum(q for q, *_ in fills)
    return sum((q * p for q, p, *_ in fills), Decimal("0")) / total if total else Decimal("0")


def _pair(rows: list[dict[str, Any]]) -> list[_Trade]:
    from app.execution.live_safety import _TAG
    from app.live_account.service import _dec, _int

    fallback = datetime.now(timezone.utc)
    filled = [r for r in rows if _int(r.get("filledshares")) > 0 and _dec(r.get("averageprice")) > 0]
    filled.sort(key=lambda r: (_at(r) or fallback, str(r.get("orderid"))))
    trades: list[_Trade] = []
    algo: dict[tuple[str, str], _Trade] = {}
    manual: dict[str, _Trade] = {}
    for r in filled:
        symbol, buy = str(r.get("tradingsymbol") or ""), str(r.get("transactiontype") or "").upper() == "BUY"
        left, price, at, oid = _int(r.get("filledshares")), _dec(r.get("averageprice")), _at(r) or fallback, str(r.get("orderid"))
        side = "buys" if buy else "sells"
        tag = _TAG.match(str(r.get("ordertag") or ""))
        if tag:
            t = algo.get((symbol, tag.group(3)))
            if t is None:
                t = algo[(symbol, tag.group(3))] = _Trade(f"{symbol}|{tag.group(3)}", symbol, True)
                trades.append(t)
            getattr(t, side).append((left, price, at, oid))
            if not buy:
                t.reason = "TARGET" if tag.group(1) == "ALGOT" else str(r.get("exit_reason") or t.reason or "ALGO_EXIT")
            continue
        if not buy and symbol not in manual:
            # Sold by hand in the Angel One app: it closes the algo's open position of this contract.
            for t in trades:
                if t.algo and t.symbol == symbol and t.open_quantity > 0 and left > 0:
                    n = min(left, t.open_quantity)
                    t.sells.append((n, price, at, oid))
                    t.reason = "CLOSED_IN_ANGEL_ONE"
                    left -= n
        while left > 0:
            t = manual.get(symbol)
            if t is None:
                t = manual[symbol] = _Trade(f"{symbol}|{oid}", symbol, False)
                trades.append(t)
            net = t.open_quantity
            closing = (net > 0 and not buy) or (net < 0 and buy)
            n = min(left, abs(net)) if closing else left
            getattr(t, side).append((n, price, at, oid))
            left -= n
            if t.open_quantity == 0:
                manual.pop(symbol)  # flat again: the next order starts a new trade
    return trades


CENT = Decimal("0.01")
_CHARGE_KEYS = {"brokerage": "brokerage", "stt": "stt", "exchange_txn_charges": "exchange_txn", "gst": "gst",
                "stamp_duty": "stamp_duty", "sebi_charges": "sebi_charges", "transaction_costs": "total_charges"}


def order_charges(row: dict[str, Any]) -> dict[str, Decimal]:
    """Estimated charges of one order (zero when nothing was filled)."""
    from app.live_account.service import _dec, _int
    from app.portfolio.service import calculate_fno_charges

    filled, price = _int(row.get("filledshares")), _dec(row.get("averageprice"))
    if filled <= 0 or price <= 0 or str(row.get("tradingsymbol") or "")[-2:] not in ("CE", "PE"):
        return {k: Decimal("0") for k in _CHARGE_KEYS}
    c = calculate_fno_charges(str(row.get("transactiontype") or "").upper(), filled, price)
    return {k: Decimal(getattr(c, attr)) for k, attr in _CHARGE_KEYS.items()}


def _charges(trade: _Trade, closed: int, orders: dict[str, dict[str, Any]]) -> dict[str, Decimal]:
    """The closed part's share of its orders' charges, so the trades always add up to the orders."""
    from app.live_account.service import _int

    out = {k: Decimal("0") for k in _CHARGE_KEYS}
    for fills in (trade.buys, trade.sells):
        left = closed
        for q, _price, _at_, oid in fills:
            n = min(q, left)
            if n <= 0:
                break
            left -= n
            order = orders[oid]
            for k, v in order_charges(order).items():
                out[k] += v * n / _int(order.get("filledshares"))
    return out


def trades_from_orders(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Closed (or partly closed) trades of one day's orders, in the page's trade format."""
    from app.live_account.service import _iso, _money, _stable_id

    out: list[dict[str, Any]] = []
    orders = {str(r.get("orderid")): r for r in rows}
    for t in _pair(rows):
        closed = min(t.qty("buys"), t.qty("sells"))
        if closed <= 0:
            continue
        entry, exit_ = _average(t.buys), _average(t.sells)
        gross = (exit_ - entry) * closed
        costs = _charges(t, closed, orders)
        times = [f[2] for f in (*t.buys, *t.sells)]
        out.append({
            "id": _stable_id(t.key, min(times).isoformat()),
            "instrument_identifier": t.symbol,
            "entry_quantity": t.qty("buys"),
            "exit_quantity": closed,
            "average_entry_price": _money(entry),
            "average_exit_price": _money(exit_),
            "gross_realized_pnl": _money(gross),
            **{k: _money(v) for k, v in costs.items()},
            "net_realized_pnl": _money(gross - costs["transaction_costs"]),
            "exit_reason": t.reason if t.algo else "MANUAL",
            "status": "CLOSED" if t.open_quantity == 0 else "PARTIAL",
            "opened_at": _iso(min(times)),
            "closed_at": _iso(max(times)),
            "source": "BROKER",
        })
    return out


def pnl_history(user_id: Optional[str], today_trades: list[dict[str, Any]], today: str) -> dict[str, Any]:
    """Same shape as the paper P&L history: closed LIVE trades per trading day, newest first."""
    per_day = {d: trades_from_orders(rows) for d, rows in stored_days(user_id).items()}
    if today_trades or today not in per_day:
        per_day[today] = today_trades
    days, totals = trade_days(per_day)
    return {"days": days, "totals": totals, "today_reset": None}


def trade_days(per_day: dict[str, list[dict[str, Any]]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """(trading days with their trades, newest first; totals) of {day: trades}."""
    totals = {"trades": 0, "wins": 0, "losses": 0, "gross": Decimal("0"), "costs": Decimal("0"), "net": Decimal("0")}
    days: list[dict[str, Any]] = []

    def money(b: dict[str, Any]) -> dict[str, Any]:
        return {**b, **{k: str(b[k].quantize(CENT, rounding=ROUND_HALF_UP)) for k in ("gross", "costs", "net")}}

    for day in sorted(per_day, reverse=True):
        trades = sorted(per_day[day], key=lambda t: t["closed_at"] or t["opened_at"], reverse=True)
        if not trades:
            continue
        b: dict[str, Any] = {"date": day, "trades": 0, "wins": 0, "losses": 0, "gross": Decimal("0"),
                             "costs": Decimal("0"), "net": Decimal("0"), "items": []}
        for t in trades:
            gross, costs, net = (Decimal(t[k]) for k in ("gross_realized_pnl", "transaction_costs", "net_realized_pnl"))
            for x in (b, totals):
                x["trades"] += 1
                x["gross"] += gross
                x["costs"] += costs
                x["net"] += net
                x["wins"] += net > 0
                x["losses"] += net < 0
            b["items"].append({
                "id": t["id"], "instrument": t["instrument_identifier"], "quantity": t["exit_quantity"],
                "entry_price": t["average_entry_price"], "exit_price": t["average_exit_price"],
                "gross": t["gross_realized_pnl"], "costs": t["transaction_costs"], "net": t["net_realized_pnl"],
                "exit_reason": t["exit_reason"], "opened_at": t["opened_at"], "closed_at": t["closed_at"],
            })
        days.append(money(b))
    return days, money(totals)
