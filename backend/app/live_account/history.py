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
         "orderstatus", "status", "text", "updatetime", "exchtime", "exit_reason")
_LOCK = threading.Lock()
_SAVED: dict[tuple[str, str], tuple[int, float]] = {}   # (user, day) -> (content hash, when)
_EXIT_REASON: dict[str, str] = {}                       # order id -> why the algo sold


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
        _SAVED.clear()
        _EXIT_REASON.clear()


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
                    if old.get("exit_reason") and not o.get("exit_reason"):
                        o = {**o, "exit_reason": old["exit_reason"]}  # known before a restart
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


def _charges(trade: _Trade, closed: int) -> dict[str, Decimal]:
    """Estimated charges of the closed part. Brokerage is per order, however many fills it had."""
    from app.portfolio.service import calculate_fno_charges

    out = {k: Decimal("0") for k in _CHARGE_KEYS}
    if trade.symbol[-2:] not in ("CE", "PE"):
        return out
    for side, fills in (("BUY", trade.buys), ("SELL", trade.sells)):
        left = closed
        for q, price, _at_, _oid in fills:
            n = min(q, left)
            if n <= 0:
                break
            left -= n
            c = calculate_fno_charges(side, n, price)
            for k, attr in _CHARGE_KEYS.items():
                out[k] += Decimal(getattr(c, attr))
    return out


def trades_from_orders(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Closed (or partly closed) trades of one day's orders, in the page's trade format."""
    from app.live_account.service import _iso, _money, _stable_id

    out: list[dict[str, Any]] = []
    for t in _pair(rows):
        closed = min(t.qty("buys"), t.qty("sells"))
        if closed <= 0:
            continue
        entry, exit_ = _average(t.buys), _average(t.sells)
        gross = (exit_ - entry) * closed
        costs = _charges(t, closed)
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
    return {"days": days, "totals": money(totals), "today_reset": None}
