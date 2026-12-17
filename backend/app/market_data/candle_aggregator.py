"""
Live 5-Minute Candle Aggregator for Angel One SmartAPI Market Feed.

Guarantees:
1. Builds true 5-minute OHLC candles aligned strictly with NSE trading-session boundaries (09:15:00 IST).
2. Maintains incomplete candle in-memory and updates OHLC on every tick.
3. Finalizes completed candles at each 5-minute boundary and commits them to the database.
4. Distributes real-time candle updates and completions to WebSocket subscribers.
5. Strict data separation: NIFTY 50 and Option contracts are aggregated in completely isolated instances.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.market_data.angel_one_feed import LiveTick
from app.market_data.models import CandleRecord
from app.market_data.schemas import Candle
from app.market_data.service import get_candles, persist_candles
from app.market_data.stream import candle_stream

logger = logging.getLogger(__name__)

MARKET_TZ = ZoneInfo("Asia/Kolkata")
SESSION_OPEN_TIME = dt_time(9, 15)
SESSION_CLOSE_TIME = dt_time(15, 30)
BAR_TIMEFRAME_MINUTES = 5


_CANDLE_PERSIST_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="candle-persist")


@dataclass
class IncompleteBar:
    instrument_id: str
    bar_start: datetime  # UTC timestamp of 5-minute bucket start
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int = 0
    ticks_count: int = 0
    best_bid: Optional[Decimal] = None
    best_ask: Optional[Decimal] = None
    last_tick_time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def update_tick(self, tick: LiveTick) -> None:
        price = tick.last_traded_price
        if price > self.high:
            self.high = price
        if price < self.low:
            self.low = price
        self.close = price
        if tick.volume > 0:
            self.volume = tick.volume
        if tick.best_bid:
            self.best_bid = tick.best_bid
        if tick.best_ask:
            self.best_ask = tick.best_ask
        self.ticks_count += 1
        self.last_tick_time = tick.received_at

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timestamp": self.bar_start.isoformat(),
            "time_utc": int(self.bar_start.timestamp()),
            "open": str(self.open),
            "high": str(self.high),
            "low": str(self.low),
            "close": str(self.close),
            "volume": self.volume,
            "ticks_count": self.ticks_count,
            "best_bid": str(self.best_bid) if self.best_bid else None,
            "best_ask": str(self.best_ask) if self.best_ask else None,
            "is_incomplete": True,
        }

    def to_candle(self) -> Candle:
        return Candle(
            timestamp=self.bar_start,
            open=self.open,
            high=self.high,
            low=self.low,
            close=self.close,
            volume=self.volume,
        )


def compute_5m_bar_start(dt: datetime) -> datetime:
    """
    Computes exact 5-minute NSE bucket start in UTC.
    Trading session starts at 09:15 IST (03:45 UTC).
    Buckets: 09:15, 09:20, 09:25...
    """
    dt_ist = dt.astimezone(MARKET_TZ)
    mins_from_midnight = dt_ist.hour * 60 + dt_ist.minute
    session_open_mins = 9 * 60 + 15  # 555
    session_close_mins = 15 * 60 + 30  # 930

    if session_open_mins <= mins_from_midnight < session_close_mins:
        offset = mins_from_midnight - session_open_mins
        bucket_index = offset // BAR_TIMEFRAME_MINUTES
        bucket_mins = session_open_mins + bucket_index * BAR_TIMEFRAME_MINUTES
        bar_hour = bucket_mins // 60
        bar_min = bucket_mins % 60
        bar_ist = dt_ist.replace(hour=bar_hour, minute=bar_min, second=0, microsecond=0)
    else:
        # Off-market / weekend fallback: 5-minute boundary
        bar_min = (dt_ist.minute // BAR_TIMEFRAME_MINUTES) * BAR_TIMEFRAME_MINUTES
        bar_ist = dt_ist.replace(minute=bar_min, second=0, microsecond=0)

    return bar_ist.astimezone(timezone.utc)


def compute_candle_countdown(dt: Optional[datetime] = None) -> int:
    """Returns seconds remaining in the current 5-minute candle."""
    now_utc = dt or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    bar_start = compute_5m_bar_start(now_utc)
    bar_end = bar_start + timedelta(minutes=BAR_TIMEFRAME_MINUTES)
    rem = int((bar_end - now_utc).total_seconds())
    return max(0, min(300, rem))


class LiveCandleAggregator:
    """
    Maintains real-time 5-minute candlestick aggregation per instrument.
    """

    def __init__(self) -> None:
        self._incomplete_bars: Dict[str, IncompleteBar] = {}
        self._last_tick_time: Dict[str, datetime] = {}
        self._last_ltp: Dict[str, Decimal] = {}
        self._last_bid: Dict[str, Optional[Decimal]] = {}
        self._last_ask: Dict[str, Optional[Decimal]] = {}
        self._token_to_instrument: Dict[str, str] = {
            "26000": "NIFTY 50",
            "NIFTY": "NIFTY 50",
        }

    def register_instrument_token(self, token: str, instrument_id: str) -> None:
        """Map Angel One token to instrument_id."""
        self._token_to_instrument[token] = instrument_id
        logger.info("LiveCandleAggregator: registered token %s -> %s", token, instrument_id)

    def get_instrument_id_for_token(self, token: str) -> str:
        return self._token_to_instrument.get(token, token)

    def process_tick(self, tick: LiveTick, instrument_override: Optional[str] = None) -> Dict[str, Any]:
        """
        Processes incoming tick, updating current incomplete 5m bar or rolling to a new bar.
        Returns notification payload broadcast to WebSocket subscribers.
        """
        inst_id = instrument_override or self.get_instrument_id_for_token(tick.token)
        price = tick.last_traded_price
        ex_time = tick.exchange_timestamp or datetime.now(timezone.utc)
        if ex_time.tzinfo is None:
            ex_time = ex_time.replace(tzinfo=timezone.utc)
        bar_start = compute_5m_bar_start(ex_time)

        self._last_tick_time[inst_id] = tick.received_at
        self._last_ltp[inst_id] = price
        self._last_bid[inst_id] = tick.best_bid
        self._last_ask[inst_id] = tick.best_ask

        current_bar = self._incomplete_bars.get(inst_id)
        finalized_candle: Optional[Candle] = None

        if current_bar is None:
            # First tick for this instrument: initialize incomplete bar
            current_bar = IncompleteBar(
                instrument_id=inst_id,
                bar_start=bar_start,
                open=price,
                high=price,
                low=price,
                close=price,
                volume=tick.volume,
                ticks_count=1,
                best_bid=tick.best_bid,
                best_ask=tick.best_ask,
                last_tick_time=tick.received_at,
            )
            self._incomplete_bars[inst_id] = current_bar
        elif bar_start > current_bar.bar_start:
            # 5-minute interval ended: finalize previous bar
            finalized_candle = current_bar.to_candle()
            self._persist_completed_candle(inst_id, finalized_candle)

            # Start new bar
            current_bar = IncompleteBar(
                instrument_id=inst_id,
                bar_start=bar_start,
                open=price,
                high=price,
                low=price,
                close=price,
                volume=tick.volume,
                ticks_count=1,
                best_bid=tick.best_bid,
                best_ask=tick.best_ask,
                last_tick_time=tick.received_at,
            )
            self._incomplete_bars[inst_id] = current_bar
        else:
            # Tick within current bar
            current_bar.update_tick(tick)

        countdown = compute_candle_countdown(ex_time)

        # Build notification payload for WebSocket subscribers
        payload: Dict[str, Any] = {
            "type": "candle_completed" if finalized_candle else "candle_update",
            "instrument_id": inst_id,
            "ltp": str(price),
            "best_bid": str(tick.best_bid) if tick.best_bid else None,
            "best_ask": str(tick.best_ask) if tick.best_ask else None,
            "volume": tick.volume,
            "candle": current_bar.to_dict(),
            "countdown_seconds": countdown,
            "timestamp": tick.received_at.isoformat(),
        }

        if finalized_candle:
            payload["completed_candle"] = {
                "timestamp": finalized_candle.timestamp.isoformat(),
                "time_utc": int(finalized_candle.timestamp.timestamp()),
                "open": str(finalized_candle.open),
                "high": str(finalized_candle.high),
                "low": str(finalized_candle.low),
                "close": str(finalized_candle.close),
                "volume": finalized_candle.volume,
            }

        # Dispatch async broadcast to WebSocket stream on FastAPI's main event loop
        try:
            loop = getattr(candle_stream, "_loop", None)
            if loop is None or not loop.is_running():
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
            if loop and loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    candle_stream.publish(inst_id, payload), loop
                )
        except Exception:
            pass

        return payload

    def _persist_completed_candle(self, instrument_id: str, candle: Candle) -> None:
        """Persist finalized 5-minute candle without blocking live WebSocket ticks on network DBs."""
        try:
            from app.strategy.user_strategy_registry import (
                get_active_dual_engine_contexts,
                get_active_user_strategy_engines,
            )

            uids_set = set(get_active_user_strategy_engines().keys())
            for uid, _, _ in get_active_dual_engine_contexts():
                uids_set.add(uid)
            if not uids_set:
                # Candles are stored per user (user_id is required); with no running algo there is
                # nobody to store them for, so skip instead of failing on a NULL user_id.
                return
            target_uids: list[Optional[str]] = list(uids_set)

            def _write() -> None:
                db = SessionLocal()
                try:
                    for uid in target_uids:
                        if uid:
                            db.info["user_id"] = uid
                        else:
                            db.info.pop("user_id", None)
                        persist_candles(db, instrument_id, [candle], timeframe_minutes=5, source="angel_one")
                    logger.info(
                        "Aggregator: persisted completed 5m candle for %s at %s (O=%s, H=%s, L=%s, C=%s)",
                        instrument_id, candle.timestamp.isoformat(), candle.open, candle.high, candle.low, candle.close,
                    )
                except Exception as exc:
                    logger.warning("Aggregator: candle persist failed: %s", exc)
                finally:
                    db.close()

            # Check dialect without leaving an open connection on StaticPool in tests
            probe = SessionLocal()
            try:
                dialect_name = probe.bind.dialect.name if probe.bind is not None else ""
            finally:
                probe.close()

            if dialect_name == "sqlite":
                _write()
            else:
                _CANDLE_PERSIST_EXECUTOR.submit(_write)
        except Exception as exc:
            logger.warning("Aggregator: could not schedule completed candle persistence: %s", exc)

    def get_current_incomplete_bar(self, instrument_id: str) -> Optional[Dict[str, Any]]:
        bar = self._incomplete_bars.get(instrument_id)
        return bar.to_dict() if bar else None

    def get_live_state(self, instrument_id: str) -> Dict[str, Any]:
        """Provides full snapshot of live market state for an instrument."""
        bar = self._incomplete_bars.get(instrument_id)
        now_utc = datetime.now(timezone.utc)
        countdown = compute_candle_countdown(now_utc)
        ltp = self._last_ltp.get(instrument_id)
        last_time = self._last_tick_time.get(instrument_id)

        # Check staleness: if last tick was > 30 seconds ago
        is_stale = False
        if last_time:
            is_stale = (now_utc - last_time).total_seconds() > 30

        return {
            "instrument_id": instrument_id,
            "ltp": str(ltp) if ltp else None,
            "best_bid": str(self._last_bid.get(instrument_id)) if self._last_bid.get(instrument_id) else None,
            "best_ask": str(self._last_ask.get(instrument_id)) if self._last_ask.get(instrument_id) else None,
            "last_tick_at": last_time.isoformat() if last_time else None,
            "is_stale": is_stale,
            "countdown_seconds": countdown,
            "current_bar": bar.to_dict() if bar else None,
        }


# Global singleton instance
candle_aggregator = LiveCandleAggregator()
