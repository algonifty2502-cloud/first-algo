"""NIFTY's price at a given moment, for the "Trigger NIFTY" column of LIVE orders.

Every NIFTY tick of the live feed is remembered (one per second). An order's price is looked up at its
exchange time; when this server did not see that moment (restart, order placed earlier), Angel One's
1-minute candle, or at least the stored 5-minute candle, gives a close value, marked as approximate.
"""
from __future__ import annotations

import bisect
import logging
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
KEEP_SECONDS = 8 * 3600
MAX_GAP_SECONDS = 5            # a tick further away than this is not "that moment"
INDEX_TOKEN = "99926000"       # NIFTY 50 in Angel One's candle API
_LOCK = threading.Lock()
_TIMES: list[int] = []
_PRICES: list[Decimal] = []


def reset() -> None:
    """Tests only."""
    with _LOCK:
        _TIMES.clear()
        _PRICES.clear()


def note(price: Decimal, at: Optional[datetime]) -> None:
    """Remember a live NIFTY tick (feed thread: memory only)."""
    at = at or datetime.now(timezone.utc)
    second = int((at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp())
    with _LOCK:
        if _TIMES and second < _TIMES[-1]:
            return
        if _TIMES and second == _TIMES[-1]:
            _PRICES[-1] = price
            return
        _TIMES.append(second)
        _PRICES.append(price)
        if len(_TIMES) > KEEP_SECONDS + 600:
            del _TIMES[:600], _PRICES[:600]


def seen_at(at: datetime) -> Optional[Decimal]:
    """The last tick at or just before this moment, None when the feed was not watched then."""
    second = int(at.timestamp())
    with _LOCK:
        i = bisect.bisect_right(_TIMES, second) - 1
        if i >= 0 and second - _TIMES[i] <= MAX_GAP_SECONDS:
            return _PRICES[i]
        if i + 1 < len(_TIMES) and _TIMES[i + 1] - second <= MAX_GAP_SECONDS:
            return _PRICES[i + 1]
    return None


def _between(open_: Any, close: Any, start: datetime, seconds: int, at: datetime) -> Decimal:
    """A point on the line from the candle's open to its close."""
    share = Decimal(str(min(max((at - start).total_seconds() / seconds, 0.0), 1.0)))
    o, c = Decimal(str(open_)), Decimal(str(close))
    return (o + (c - o) * share).quantize(Decimal("0.05"))


def from_minutes(bars: list[dict[str, Any]], at: datetime) -> Optional[Decimal]:
    for bar in bars:
        start = datetime.fromisoformat(str(bar["timestamp"]).replace("Z", "+00:00"))
        start = start if start.tzinfo else start.replace(tzinfo=IST)
        if start <= at < start + timedelta(minutes=1):
            return _between(bar["open"], bar["close"], start, 60, at)
    return None


def minute_bars(adapter: Any, first: datetime, last: datetime) -> list[dict[str, Any]]:
    """Angel One's 1-minute NIFTY candles covering these moments ([] when not available)."""
    if adapter is None or not hasattr(adapter, "fetch_historical_candles"):
        return []
    try:
        return adapter.fetch_historical_candles(
            exchange="NSE", symbol_token=INDEX_TOKEN, interval="ONE_MINUTE",
            from_date=first.astimezone(IST).strftime("%Y-%m-%d %H:%M"),
            to_date=(last.astimezone(IST) + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M"), live=True) or []
    except Exception as exc:
        logger.info("NIFTY 1-minute candles not available: %s", exc)
        return []


def from_stored_candle(at: datetime) -> Optional[Decimal]:
    """From the 5-minute NIFTY candle this app stored itself."""
    from sqlalchemy import select

    from app import db as app_db
    from app.market_data.models import CandleRecord

    try:
        with app_db.SessionLocal() as session:
            row = session.scalar(
                select(CandleRecord).where(
                    CandleRecord.instrument_id == "NIFTY 50", CandleRecord.timeframe_minutes == 5,
                    CandleRecord.source == "angel_one",
                    CandleRecord.timestamp <= at, CandleRecord.timestamp > at - timedelta(minutes=5),
                ).limit(1))
            if row is None:
                return None
            start = row.timestamp if row.timestamp.tzinfo else row.timestamp.replace(tzinfo=timezone.utc)
            return _between(row.open, row.close, start, 300, at)
    except Exception as exc:
        logger.info("Stored NIFTY candle not readable: %s", exc)
        return None
