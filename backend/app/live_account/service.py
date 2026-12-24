"""
LIVE mode account data: the user's real demat/trading account read from the connected broker.

PAPER mode keeps using the virtual paper ledger (/api/v1/portfolio, /api/v1/paper/...).
LIVE mode never reads the paper ledger: everything here comes from the broker's own APIs
(Angel One SmartAPI getRMS, getPosition, getOrderBook, getTradeBook) and is reshaped into the
same JSON the dashboard already renders, so the UI shows real data without a second layout.
"""
from __future__ import annotations

import logging
import threading
import time
import urllib.error
import zlib
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from app.broker.base import BrokerType
from app.live_account import history

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
# Angel One SmartAPI allows ~1 request/second per endpoint (getPosition, getOrderBook, getRMS).
# Exceeding it returns HTTP 403 "Access denied because of exceeding access rate".
_CACHE_TTL_SECONDS = 3.0          # dashboard polls every 2-5s; serve one broker read to all of them
_MIN_CALL_GAP_SECONDS = 1.2       # never call the same endpoint faster than Angel One allows
_RATE_LIMIT_RETRY_DELAY = 1.3     # one retry after a 403 rate-limit response
_STALE_OK_SECONDS = 60.0          # on a broker error, show the last real data instead of failing
_CACHE: dict[tuple[str, str], tuple[float, Any]] = {}
_LAST_CALL: dict[tuple[str, str], float] = {}
_KEY_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_CACHE_LOCK = threading.Lock()


class LiveAccountError(Exception):
    """The broker account cannot be read (not connected, unsupported broker, API error)."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _dec(value: Any) -> Decimal:
    try:
        if value in (None, ""):
            return Decimal("0")
        return Decimal(str(value).replace(",", ""))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _money(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01")))


def _int(value: Any) -> int:
    try:
        return int(Decimal(str(value or 0)))
    except (InvalidOperation, ValueError):
        return 0


def _stable_id(*parts: Any) -> int:
    return zlib.crc32("|".join(str(p) for p in parts).encode()) & 0x7FFFFFFF


def _parse_broker_time(value: Any) -> Optional[datetime]:
    """Angel One timestamps look like '08-Dec-2026 09:20:11' (IST)."""
    if not value:
        return None
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(str(value).strip(), fmt).replace(tzinfo=IST).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def today_ist() -> str:
    return datetime.now(IST).date().isoformat()


def _connected_angel_adapter(user_id: Optional[str], db: Any = None):
    from app.broker.registry import get_user_broker_registry

    registry = get_user_broker_registry(user_id, db=db)
    selected = registry.get_selected_broker()
    if selected != BrokerType.ANGEL_ONE:
        raise LiveAccountError(
            f"Live account data is available for Angel One only; selected route is {selected.value}."
        )
    adapter = registry.get_adapter(BrokerType.ANGEL_ONE)
    if not getattr(adapter, "_connected", False) or not getattr(adapter, "_jwt_token", None):
        raise LiveAccountError("Angel One demat account is not connected. Connect it in Multi-Broker to view live data.")
    if str(adapter._jwt_token).startswith("ao_sim_"):
        raise LiveAccountError(
            "Angel One is connected in SANDBOX mode (no PIN/TOTP), so there is no real demat session. "
            "Reconnect Angel One in Multi-Broker with PIN and TOTP to view live account data."
        )
    return adapter


# Angel One gateway error codes meaning the session token is invalid/expired.
_SESSION_ERROR_CODES = {"AG8001", "AG8002", "AG8003", "AB1010", "AB8050", "AB8051"}


def _broker_error(resp: dict[str, Any]) -> Optional[str]:
    """
    Return an error text if a SmartAPI reply is a failure, else None.
    Angel One replies either {status, message, errorcode, data} or, from its API gateway,
    {success: false, message, errorCode, data: ""} (e.g. invalid/expired token).
    """
    code = str(resp.get("errorcode") or resp.get("errorCode") or "").strip()
    failed = resp.get("status") is False or resp.get("success") is False or (code and code not in ("0",))
    if not failed:
        return None
    msg = str(resp.get("message") or "unknown error")
    if code in _SESSION_ERROR_CODES:
        return f"session expired or invalid ({code}: {msg}). Reconnect Angel One in Multi-Broker"
    return f"{msg}{f' ({code})' if code else ''}"


def _http_error_text(exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read().decode(errors="replace").strip()
    except Exception:
        body = ""
    return f"HTTP {exc.code}{(': ' + body[:200]) if body else ''}"


def _key_lock(cache_key: tuple[str, str]) -> threading.Lock:
    with _CACHE_LOCK:
        lock = _KEY_LOCKS.get(cache_key)
        if lock is None:
            lock = threading.Lock()
            _KEY_LOCKS[cache_key] = lock
        return lock


def _call_broker(cache_key: tuple[str, str], key: str, call: Callable[[], dict[str, Any]]) -> Any:
    """One broker call, spaced to Angel One's per-endpoint rate limit, with one retry on a 403."""
    for attempt in (1, 2):
        with _CACHE_LOCK:
            last = _LAST_CALL.get(cache_key, 0.0)
        wait = _MIN_CALL_GAP_SECONDS - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
        with _CACHE_LOCK:
            _LAST_CALL[cache_key] = time.monotonic()
        try:
            resp = call()
        except PermissionError as exc:
            raise LiveAccountError(str(exc)) from exc
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429) and attempt == 1:
                logger.info("Angel One %s rate-limited (HTTP %s); retrying once", key, exc.code)
                time.sleep(_RATE_LIMIT_RETRY_DELAY)
                continue
            raise LiveAccountError(f"Angel One {key} request failed: {_http_error_text(exc)}") from exc
        except Exception as exc:
            raise LiveAccountError(f"Angel One {key} request failed: {exc}") from exc
        if not isinstance(resp, dict):
            raise LiveAccountError(f"Angel One {key} error: unexpected response")
        err = _broker_error(resp)
        if err:
            raise LiveAccountError(f"Angel One {key} error: {err}")
        return resp.get("data")
    raise LiveAccountError(f"Angel One {key} request failed: rate limited")


def _fetch(user_id: Optional[str], key: str, call: Callable[[], dict[str, Any]]) -> Any:
    """
    Read one SmartAPI endpoint for the user. Concurrent dashboard requests share a single
    broker call (per user + endpoint), results are cached briefly, and if the broker refuses
    a call the last real data (<= 60s old) is returned instead of an error.
    """
    cache_key = (user_id or "__default__", key)
    with _CACHE_LOCK:
        hit = _CACHE.get(cache_key)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL_SECONDS:
        return hit[1]

    with _key_lock(cache_key):
        # Another request may have refreshed it while we waited for the lock.
        with _CACHE_LOCK:
            hit = _CACHE.get(cache_key)
        if hit and time.monotonic() - hit[0] < _CACHE_TTL_SECONDS:
            return hit[1]
        try:
            data = _call_broker(cache_key, key, call)
        except LiveAccountError as exc:
            if hit and time.monotonic() - hit[0] < _STALE_OK_SECONDS:
                logger.warning("%s; serving last broker data (%.0fs old)", exc, time.monotonic() - hit[0])
                return hit[1]
            logger.warning("%s", exc)
            raise
        with _CACHE_LOCK:
            _CACHE[cache_key] = (time.monotonic(), data)
        return data


def clear_live_account_cache(user_id: Optional[str] = None) -> None:
    with _CACHE_LOCK:
        for store in (_CACHE, _LAST_CALL):
            for k in [k for k in store if user_id is None or k[0] == user_id]:
                store.pop(k, None)
        for k in [k for k in _LAST_GOOD_RMS if user_id is None or k == user_id]:
            _LAST_GOOD_RMS.pop(k, None)


# ---------------------------------------------------------------------------
# Raw broker reads
# ---------------------------------------------------------------------------
_RMS_KEY = "funds (getRMS)"
# Last non-empty getRMS payload per user (wall-clock time, data). Angel One sometimes answers
# getRMS with status=true but data=null (e.g. outside market hours / RMS maintenance); the
# dashboard then shows the last real funds instead of blanks, clearly marked as stale.
_LAST_GOOD_RMS: dict[str, tuple[datetime, dict[str, Any]]] = {}


def _rms_has_values(data: Any) -> bool:
    return isinstance(data, dict) and any(data.get(k) not in (None, "") for k in ("net", "availablecash", "utiliseddebits"))


def _rms(user_id, adapter) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (rms, status). status = {state: LIVE|STALE|UNAVAILABLE, message, as_of}."""
    user_key = user_id or "__default__"
    error: Optional[str] = None
    raw: dict[str, Any] = {}

    def _call() -> dict[str, Any]:
        resp = adapter.fetch_rms()
        raw["resp"] = resp
        return resp

    try:
        data = _fetch(user_id, _RMS_KEY, _call)
    except LiveAccountError as exc:
        data, error = None, str(exc)
    if not error and not _rms_has_values(data) and "resp" in raw:
        r = raw["resp"] if isinstance(raw["resp"], dict) else {}
        d = r.get("data")
        logger.warning(
            "Angel One getRMS empty reply: status=%r success=%r message=%r errorcode=%r data_type=%s data_keys=%s",
            r.get("status"), r.get("success"), r.get("message"), r.get("errorcode") or r.get("errorCode"),
            type(d).__name__, sorted(d.keys())[:20] if isinstance(d, dict) else None,
        )

    if _rms_has_values(data):
        now = datetime.now(timezone.utc)
        with _CACHE_LOCK:
            _LAST_GOOD_RMS[user_key] = (now, data)
        return data, {"state": "LIVE", "message": None, "as_of": now.isoformat()}

    # Empty answer: never keep it cached, so the next poll asks the broker again.
    with _CACHE_LOCK:
        _CACHE.pop((user_key, _RMS_KEY), None)
        last = _LAST_GOOD_RMS.get(user_key)
    reason = error or "Angel One getRMS returned no funds data"
    if last:
        as_of, good = last
        logger.warning("%s; serving last known funds from %s", reason, as_of.isoformat())
        return good, {
            "state": "STALE",
            "message": f"{reason}. Showing last known funds from {as_of.astimezone(IST).strftime('%H:%M')} IST.",
            "as_of": as_of.isoformat(),
        }
    logger.warning("%s", reason)
    return {}, {"state": "UNAVAILABLE", "message": f"{reason}. Funds will appear once the broker returns them.", "as_of": None}


def _reader(adapter: Any, name: str, fetch: Callable[[], dict[str, Any]]) -> Callable[[], dict[str, Any]]:
    """The page shares replies with the order checks, so it never uses up their request limit."""
    recent = getattr(adapter, "recent_or_fetch", None)
    return (lambda: recent(name)) if recent is not None else fetch


def _demat_funds(rms: dict[str, Any]) -> dict[str, Decimal]:
    """The money that can be traded with now, as "Trading balance" in the Angel One app.

    `utiliseddebits` is what today's trades changed: premium paid and charges, less premium received.
    While it is positive (a position is open, or the day is in loss) getRMS has already taken it out of
    `availablecash`; a profit (negative) is not in `availablecash` yet and is added here.
    Checked on the real account: 23 Dec 2026, all closed, 10306.03 - (-30.79) = 10336.82; 24 Dec 2026,
    position open, cash 4395.48 and used 5908.56, together the day's opening balance 10304.04.
    """
    cash = rms.get("availablecash")
    cash, changed = _dec(rms.get("net") if cash in (None, "") else cash), _dec(rms.get("utiliseddebits"))
    available, used = cash - min(Decimal("0"), changed), max(Decimal("0"), changed)
    return {"available": available, "used": used, "total": available + used}


def _positions(user_id, adapter) -> list[dict[str, Any]]:
    return list(_fetch(user_id, "positions (getPosition)", _reader(adapter, "getPosition", adapter.fetch_positions)) or [])


def _order_book(user_id, adapter) -> list[dict[str, Any]]:
    rows = list(_fetch(user_id, "orders (getOrderBook)", _reader(adapter, "getOrderBook", adapter.fetch_order_book)) or [])
    history.add_details(user_id, rows, adapter)
    history.save_orders(user_id, rows)
    return rows


def _day_result(positions: list[dict[str, Any]], orders: list[dict[str, Any]],
                trades: list[dict[str, Any]]) -> dict[str, Decimal]:
    """Today's result from the exact fill prices of the orders.

    Angel One's own P&L field uses average prices rounded to 2 decimals, so after several trades it is
    off by a rupee or two. gross = realised + unrealised; net = gross - charges of every order so far.
    """
    gross = Decimal("0")
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for o in orders:
        if _int(o.get("filledshares")) > 0 and _dec(o.get("averageprice")) > 0:
            by_symbol.setdefault(str(o.get("tradingsymbol") or ""), []).append(o)
    pos_symbols: dict[str, list[dict[str, Any]]] = {}
    for p in positions:
        pos_symbols.setdefault(str(p.get("tradingsymbol") or ""), []).append(p)
    realised = Decimal("0")
    trade_gross: dict[str, Decimal] = {}
    for t in trades:
        trade_gross[t["instrument_identifier"]] = trade_gross.get(t["instrument_identifier"], Decimal("0")) + _dec(t["gross_realized_pnl"])
    for symbol in dict.fromkeys([*by_symbol, *pos_symbols]):
        rows, pos = by_symbol.get(symbol, []), pos_symbols.get(symbol, [])
        net_qty, cash = 0, Decimal("0")
        for o in rows:
            q = _int(o.get("filledshares"))
            sign = 1 if str(o.get("transactiontype") or "").upper() == "BUY" else -1
            net_qty += sign * q
            cash -= sign * q * _dec(o.get("averageprice"))
        held = sum(_int(p.get("netqty")) for p in pos)
        # The row that is still open has the current price.
        ltp = next((_dec(p.get("ltp")) for p in sorted(pos, key=lambda p: _int(p.get("netqty")) == 0)
                    if _dec(p.get("ltp")) > 0), Decimal("0"))
        if rows and net_qty == held and (held == 0 or ltp > 0):
            gross += cash + held * ltp
            realised += trade_gross.get(symbol, Decimal("0"))
        else:
            # Bought on an earlier day, or no price: only Angel One knows this position's result.
            total = sum((_dec(p.get("pnl")) for p in pos), Decimal("0"))
            done = sum((_dec(p.get("realised")) for p in pos), Decimal("0"))
            gross += total if total else done + sum((_dec(p.get("unrealised")) for p in pos), Decimal("0"))
            realised += done
    charges = sum((history.order_charges(o)["transaction_costs"] for o in orders), Decimal("0"))
    closed_charges = sum((_dec(t.get("transaction_costs")) for t in trades), Decimal("0"))
    return {"gross": gross, "charges": charges, "net": gross - charges, "realised": realised,
            "unrealised": gross - realised, "realised_net": realised - closed_charges,
            "unrealised_net": gross - realised - (charges - closed_charges)}


def _today_trades(positions: list[dict[str, Any]], orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Today's trades from the order book; a round trip it does not explain comes from the positions."""
    trades = history.trades_from_orders(orders)
    known = {t["instrument_identifier"] for t in trades}
    _open, closed = _position_rows(positions, orders)
    return trades + [t for t in closed if t["instrument_identifier"] not in known]


# ---------------------------------------------------------------------------
# Mapping to dashboard shapes
# ---------------------------------------------------------------------------
_ORDER_STATUS = {
    "complete": "FILLED",
    "rejected": "REJECTED",
    "cancelled": "CANCELLED",
}


def _map_order(o: dict[str, Any]) -> dict[str, Any]:
    qty = _int(o.get("quantity"))
    filled = _int(o.get("filledshares"))
    raw_status = str(o.get("orderstatus") or o.get("status") or "").strip().lower()
    status = _ORDER_STATUS.get(raw_status)
    if status is None:
        status = "PARTIALLY_FILLED" if 0 < filled < qty else "PENDING"
    avg = _dec(o.get("averageprice"))
    created = _parse_broker_time(o.get("updatetime")) or _parse_broker_time(o.get("exchtime"))
    return {
        "order_id": str(o.get("orderid") or ""),
        "instrument_identifier": str(o.get("tradingsymbol") or ""),
        "side": str(o.get("transactiontype") or "").upper(),
        "algo_order": str(o.get("ordertag") or "").startswith(("ALGO", "EXIT")),
        "requested_quantity": qty,
        "filled_quantity": filled,
        "average_fill_price": _money(avg) if avg > 0 else None,
        "reference_price": _money(_dec(o.get("price")) if _dec(o.get("price")) > 0 else avg),
        "status": status,
        "rejection_reason": (o.get("text") or None) if status == "REJECTED" else None,
        "order_type": str(o.get("ordertype") or "MARKET").upper(),
        # NIFTY at the moment of the order (the order's own trigger is in the option's price).
        "trigger_price": _money(_dec(o.get("nifty_at"))) if o.get("nifty_at") else None,
        "trigger_price_exact": bool(o.get("nifty_exact")),
        "charges": _money(history.order_charges(o)["transaction_costs"]),
        "exit_reason": o.get("exit_reason"),
        "created_at": _iso(created) or datetime.now(timezone.utc).isoformat(),
        "product_type": o.get("producttype"),
        "exchange": o.get("exchange"),
        "source": "BROKER",
    }


def _symbol_times(orders: list[dict[str, Any]]) -> dict[str, tuple[Optional[datetime], Optional[datetime]]]:
    times: dict[str, list[datetime]] = {}
    for o in orders:
        if str(o.get("orderstatus") or o.get("status") or "").lower() != "complete":
            continue
        t = _parse_broker_time(o.get("updatetime")) or _parse_broker_time(o.get("exchtime"))
        if t:
            times.setdefault(str(o.get("tradingsymbol") or ""), []).append(t)
    return {sym: (min(ts), max(ts)) for sym, ts in times.items()}


def _open_lot(orders: list[dict[str, Any]], net_qty: int) -> Optional[tuple[Decimal, datetime]]:
    """(entry price, opened at) of the quantity held now, from the fills of today's orders.

    Angel One's `netprice` and `unrealised` mix in every earlier trade of the day on the same contract
    (bought 70, sold 74.25, bought again at 51.65: netprice 47.40), so they are not the entry price of
    the open position. None when today's orders do not explain it (bought on an earlier day).
    """
    held = [t for t in history._pair(orders) if t.open_quantity != 0]
    if not held or sum(t.open_quantity for t in held) != net_qty or any(t.open_quantity * net_qty < 0 for t in held):
        return None
    fills = [(t.open_quantity, t.buys if net_qty > 0 else t.sells) for t in held]
    entry = sum((q * history._average(f) for q, f in fills), Decimal("0")) / net_qty
    return entry, min(f[0][2] for _q, f in fills)


def _exit_orders(orders: list[dict[str, Any]], long: bool) -> tuple[Optional[Decimal], Optional[Decimal]]:
    """(stop loss, target) from the orders waiting at Angel One to close this position."""
    stops, targets = [], []
    for o in orders:
        if (str(o.get("transactiontype") or "").upper() == "SELL") != long:
            continue
        if _map_order(o)["status"] not in ("PENDING", "PARTIALLY_FILLED"):
            continue
        kind = str(o.get("ordertype") or "").upper()
        if kind.startswith("STOPLOSS") and _dec(o.get("triggerprice")) > 0:
            stops.append(_dec(o.get("triggerprice")))
        elif kind == "LIMIT" and _dec(o.get("price")) > 0:
            targets.append(_dec(o.get("price")))
    # Several orders: the one the price reaches first.
    first_stop, first_target = (max, min) if long else (min, max)
    return first_stop(stops) if stops else None, first_target(targets) if targets else None


def _position_rows(positions: list[dict[str, Any]], orders: list[dict[str, Any]]) -> tuple[list[dict], list[dict]]:
    """Split broker day positions into open positions and closed round-trip 'trades'."""
    times = _symbol_times(orders)
    open_rows: list[dict] = []
    closed_rows: list[dict] = []
    for p in positions:
        sym = str(p.get("tradingsymbol") or "")
        net_qty = _int(p.get("netqty"))
        buy_qty = _int(p.get("buyqty") or p.get("cfbuyqty"))
        sell_qty = _int(p.get("sellqty") or p.get("cfsellqty"))
        buy_avg = _dec(p.get("buyavgprice") or p.get("totalbuyavgprice"))
        sell_avg = _dec(p.get("sellavgprice") or p.get("totalsellavgprice"))
        realised = _dec(p.get("realised"))
        unrealised = _dec(p.get("unrealised"))
        ltp = _dec(p.get("ltp"))
        first_at, last_at = times.get(sym, (None, None))
        pid = _stable_id(sym, p.get("symboltoken"), p.get("producttype"))
        if net_qty != 0:
            entry = _dec(p.get("netprice") or p.get("avgnetprice")) or (buy_avg if net_qty > 0 else sell_avg)
            opened_at, product = first_at, p.get("producttype")
            own = [o for o in orders if str(o.get("tradingsymbol") or "") == sym
                   and (not product or o.get("producttype") in (None, "", product))]
            lot = _open_lot(own, net_qty)
            if lot is not None:
                entry, opened_at = lot
                if ltp > 0:
                    unrealised = (ltp - entry) * net_qty
            stop, target = _exit_orders(own, net_qty > 0)
            open_rows.append({
                "id": pid,
                "instrument_identifier": sym,
                "quantity": net_qty,
                "average_entry_price": _money(entry),
                "stop_loss_price": _money(stop) if stop is not None else None,
                "target_price": _money(target) if target is not None else None,
                "opened_at": _iso(opened_at) or datetime.now(timezone.utc).isoformat(),
                "ltp": _money(ltp) if ltp > 0 else None,
                "unrealized_pnl": _money(unrealised),
                "product_type": p.get("producttype"),
                "exchange": p.get("exchange"),
                "source": "BROKER",
            })
        if buy_qty > 0 and sell_qty > 0:
            closed_qty = min(buy_qty, sell_qty)
            closed_rows.append({
                "id": pid,
                "instrument_identifier": sym,
                "entry_quantity": closed_qty,
                "exit_quantity": closed_qty,
                "average_entry_price": _money(buy_avg),
                "average_exit_price": _money(sell_avg),
                "gross_realized_pnl": _money(realised),
                "transaction_costs": "0.00",
                "net_realized_pnl": _money(realised),
                "exit_reason": None,
                "status": "CLOSED" if net_qty == 0 else "PARTIAL",
                "opened_at": _iso(first_at) or datetime.now(timezone.utc).isoformat(),
                "closed_at": _iso(last_at),
                "source": "BROKER",
            })
    return open_rows, closed_rows


# ---------------------------------------------------------------------------
# Public reads (used by routes)
# ---------------------------------------------------------------------------
def live_orders(user_id: Optional[str], db: Any = None, order_date: Optional[str] = None, limit: int = 100) -> list[dict]:
    # Angel One's order book only holds the current trading day; earlier days come from our own copy.
    adapter = _connected_angel_adapter(user_id, db)
    if order_date and order_date != today_ist():
        raw = history.stored_days(user_id, order_date).get(order_date, [])
    else:
        raw = _order_book(user_id, adapter)
    rows = [_map_order(o) for o in raw]
    rows.sort(key=lambda r: r["created_at"], reverse=True)
    return rows[:limit]


def live_trades(user_id: Optional[str], db: Any = None, trade_date: Optional[str] = None, limit: int = 100) -> list[dict]:
    adapter = _connected_angel_adapter(user_id, db)
    if trade_date and trade_date != today_ist():
        closed = history.trades_from_orders(history.stored_days(user_id, trade_date).get(trade_date, []))
    else:
        closed = _today_trades(_positions(user_id, adapter), _order_book(user_id, adapter))
        if not trade_date:
            for day, raw in history.stored_days(user_id, limit_days=60).items():
                if day != today_ist():
                    closed.extend(history.trades_from_orders(raw))
    closed.sort(key=lambda r: r["closed_at"] or r["opened_at"], reverse=True)
    return closed[:limit]


def live_pnl_history(user_id: Optional[str], db: Any = None) -> dict[str, Any]:
    """All stored LIVE trades per day; today's are read fresh when Angel One answers."""
    try:
        adapter = _connected_angel_adapter(user_id, db)
        today = _today_trades(_positions(user_id, adapter), _order_book(user_id, adapter))
    except LiveAccountError as exc:
        logger.info("LIVE P&L history without fresh data: %s", exc)
        today = []
    return history.pnl_history(user_id, today, today_ist())


def live_daily_pnl(user_id: Optional[str], db: Any = None) -> Optional[Decimal]:
    """Today's demat P&L (realised + open MTM) from Angel One positions, or None if it cannot be read."""
    try:
        adapter = _connected_angel_adapter(user_id, db)
        positions = _positions(user_id, adapter)
    except Exception as exc:
        logger.warning("Live daily P&L unavailable for %s: %s", user_id, exc)
        return None
    if not positions:
        return Decimal("0")
    day_pnl = sum((_dec(p.get("pnl")) for p in positions), Decimal("0"))
    if day_pnl == 0:
        realised = sum((_dec(p.get("realised")) for p in positions), Decimal("0"))
        unrealised = sum((_dec(p.get("unrealised")) for p in positions), Decimal("0"))
        day_pnl = realised + unrealised
    return day_pnl


def _algo_engine(user_id: Optional[str], symbol: str):
    """(side, engine) of the algo position on this contract, else (None, None)."""
    from app.execution.live_state import is_real_position
    from app.strategy import user_strategy_registry as usr

    with usr._REGISTRY_LOCK:
        engines = dict(usr._user_side_engines.get(user_id or "", {}))
    for side, eng in engines.items():
        if is_real_position(eng.setup) and eng.setup.selected_contract_id == symbol:
            return side, eng
    return None, None


def _mark_algo_positions(user_id: Optional[str], rows: list[dict]) -> None:
    """Show the algo's own SL / target on its position; others keep those of their Angel One orders."""
    for row in rows:
        _side, eng = _algo_engine(user_id, row["instrument_identifier"])
        row["algo_position"] = eng is not None
        if eng is not None:
            s = eng.setup
            if s.stop_loss_level is not None:
                row["stop_loss_price"] = _money(s.stop_loss_level)
            if s.target_level is not None:
                row["target_price"] = _money(s.target_level)


def close_algo_position(user_id: Optional[str], symbol: str, db: Any) -> dict[str, Any]:
    """Sell one open algo position now, at market, through the same path as a stop loss (its resting
    target is cancelled first). The algo itself keeps running."""
    from app.execution.live_lease import live_lease
    from app.execution.live_state import is_live_now
    from app.execution.paper_bridge import _get_exec_lock, submit_live_exit

    if not is_live_now(user_id):
        raise LiveAccountError("LIVE mode is OFF: close this position in the Angel One app.")
    side, engine = _algo_engine(user_id, symbol)
    if engine is None:
        raise LiveAccountError(f"{symbol} was not opened by the algo: close it in the Angel One app.")
    if not live_lease.ensure_owner():
        raise LiveAccountError(f"LIVE orders are handled by another server ({live_lease.holder or 'unknown'}).")
    lock = _get_exec_lock(user_id, side)
    if not lock.acquire(timeout=5.0):
        raise LiveAccountError(f"{symbol}: another order is being processed. Try again in a few seconds.")
    try:
        if engine.setup.state.value == "EXIT_ORDER_PENDING" or not engine.setup.has_active_position:
            raise LiveAccountError(f"{symbol} is already being sold.")
        result = submit_live_exit(db, engine, "MANUAL_EXIT", side=side, wait=True)
    finally:
        lock.release()
    clear_live_account_cache(user_id)
    status = result.get("status")
    if status == "FAILED":
        raise LiveAccountError(f"{symbol} NOT sold: {result.get('error')}")
    if status == "FILLED":
        message = f"{symbol}: sold {result.get('quantity')} @ ₹{result.get('price')}."
    elif status == "FLAT":
        message = f"{symbol}: nothing left in the demat; the algo position is closed."
    else:
        message = f"{symbol}: SELL sent, waiting for Angel One's confirmation. Check the Order tab."
    return {"status": status, "message": message, "order_id": result.get("order_id")}


def live_portfolio_summary(user_id: Optional[str], db: Any = None) -> dict[str, Any]:
    adapter = _connected_angel_adapter(user_id, db)
    rms, funds_status = _rms(user_id, adapter)
    positions = _positions(user_id, adapter)
    orders = _order_book(user_id, adapter)
    open_rows, _closed = _position_rows(positions, orders)
    closed_rows = _today_trades(positions, orders)
    day = _day_result(positions, orders, closed_rows)
    charges = day["charges"]
    _mark_algo_positions(user_id, open_rows)

    wins = sum(1 for t in closed_rows if _dec(t["net_realized_pnl"]) > 0)
    losses = sum(1 for t in closed_rows if _dec(t["net_realized_pnl"]) < 0)
    even = len(closed_rows) - wins - losses
    decided = wins + losses
    win_rate = _money(Decimal(wins) * 100 / Decimal(decided)) if decided else None

    funds = _demat_funds(rms)
    available, used, total = funds["available"], funds["used"], funds["total"]
    latest_mark = open_rows[0]["ltp"] if len(open_rows) == 1 else None

    return {
        "total_capital": _money(total) if rms else None,
        "available_capital": _money(available) if rms else None,
        "used_capital": _money(used) if rms else None,
        "reserved_funds": "0.00",
        "current_equity": _money(total) if rms else None,
        "total_charges": _money(charges),
        "open_positions": open_rows,
        "closed_positions": len(closed_rows),
        "realized_gross_pnl": _money(day["realised"]),
        "realized_pnl": _money(day["realised_net"]),
        "unrealized_pnl": _money(day["unrealised"]),
        "daily_realized_pnl": _money(day["realised_net"]),
        "daily_unrealized_pnl": _money(day["unrealised_net"]),
        "daily_gross_pnl": _money(day["gross"]),
        "daily_pnl": _money(day["net"]),
        "winning_trades": wins,
        "losing_trades": losses,
        "break_even_trades": even,
        "win_rate_pct": win_rate,
        "brokerage_and_cost_estimate": _money(charges),
        "cost_estimate_configured": True,
        "latest_mark_price": latest_mark,
        "latest_mark_at": datetime.now(timezone.utc).isoformat() if latest_mark else None,
        "source": "BROKER",
        "broker": BrokerType.ANGEL_ONE.value,
        "funds_status": funds_status["state"],
        "funds_message": funds_status["message"],
        "funds_as_of": funds_status["as_of"],
        "funds": {
            "net": _money(_dec(rms.get("net"))),
            "available_cash": _money(available),
            "available_intraday_payin": _money(_dec(rms.get("availableintradaypayin"))),
            "available_limit_margin": _money(_dec(rms.get("availablelimitmargin"))),
            "collateral": _money(_dec(rms.get("collateral"))),
            "utilised_debits": _money(used),
            "utilised_span": _money(_dec(rms.get("utilisedspan"))),
            "utilised_option_premium": _money(_dec(rms.get("utilisedoptionpremium"))),
            "m2m_realised": _money(_dec(rms.get("m2mrealized"))),
            "m2m_unrealised": _money(_dec(rms.get("m2munrealized"))),
        },
    }


def live_broker_card(user_id: Optional[str], db: Any = None) -> dict[str, Any]:
    """Real demat figures for the Multi-Broker Angel One card (funds, margin, positions, orders today)."""
    adapter = _connected_angel_adapter(user_id, db)
    rms, funds_status = _rms(user_id, adapter)
    positions = _positions(user_id, adapter)
    orders = _order_book(user_id, adapter)
    open_rows, _closed = _position_rows(positions, orders)
    funds = _demat_funds(rms)
    return {
        "available_funds": _money(funds["available"]) if rms else None,
        "used_margin": _money(funds["used"]) if rms else None,
        "positions_count": len(open_rows),
        "orders_count": len(orders),
        "funds_status": funds_status["state"],
        "funds_message": funds_status["message"],
    }
