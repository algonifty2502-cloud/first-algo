"""Exact 5-minute candles for the CE / PE strategy legs, taken from Angel One itself.

The live feed sends sampled LTP ticks, not every trade, so a candle built from ticks can miss
the true open / high / low by a few paise or rupees. The strategy levels (C1 high / low, C2 high /
low, entry trigger, stop loss, target) must match Angel One's chart exactly, so when a 5-minute
bucket closes the leg fetches that bucket's official OHLC from SmartAPI (getCandleData) and gives
that candle to the strategy engine instead of the tick-built one.

While the fetch runs (normally 1-2 seconds) the leg's ticks are held in order and replayed right
after the official candle, so no tick is lost or reordered. A leg with an open position is never
held: its SL / target act on the live tick immediately. If Angel One does not return the candle
within DEADLINE_SECONDS, the tick-built candle is used and a warning is logged.

The strategy engine itself is unchanged: it receives the same CandleData type, only with
Angel One's numbers.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
CANDLE_PATH = "/rest/secure/angelbroking/historical/v1/getCandleData"

FIRST_FETCH_DELAY_SECONDS = 1.0   # let Angel One finalise the bucket that just closed
RETRY_INTERVAL_SECONDS = 0.7      # getCandleData allows ~3 requests / second per API key
DEADLINE_SECONDS = 8.0            # then fall back to the tick-built candle
REQUEST_TIMEOUT_SECONDS = 3.0


@dataclass
class LegGate:
    lock: threading.Lock = field(default_factory=threading.Lock)
    pending: bool = False
    held: list[Any] = field(default_factory=list)
    last_source: str = ""


_GATES: dict[tuple[str, str], LegGate] = {}
_GATES_LOCK = threading.Lock()


def leg_gate(user_id: str, side: str) -> LegGate:
    key = (user_id, side)
    with _GATES_LOCK:
        gate = _GATES.get(key)
        if gate is None:
            gate = _GATES[key] = LegGate()
        return gate


def clear_gates() -> None:
    with _GATES_LOCK:
        _GATES.clear()


def _live_adapter(user_id: str):
    """The user's authenticated Angel One adapter, or None."""
    from app.broker.base import BrokerType
    from app.broker.registry import get_user_broker_registry

    adapter = get_user_broker_registry(user_id).get_adapter(BrokerType.ANGEL_ONE)
    if not getattr(adapter, "_connected", False) or not getattr(adapter, "_live_authenticated", False):
        return None
    return adapter


def source_available(user_id: str) -> bool:
    try:
        return _live_adapter(user_id) is not None
    except Exception:
        return False


def buffer_if_held(user_id: str, side: str, tick: Any) -> bool:
    """While the leg waits for its official candle, keep the tick for replay. True when held."""
    gate = leg_gate(user_id, side)
    with gate.lock:
        if gate.pending:
            gate.held.append(tick)
            return True
    return False


def _ist_minute(ts: datetime) -> str:
    return ts.astimezone(IST).strftime("%Y-%m-%d %H:%M")


def _parse_ts(raw: Any) -> Optional[datetime]:
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=IST)


def fetch_official_candle(adapter: Any, token: str, bucket_start: datetime, exchange: str = "NFO"):
    """Angel One's own OHLC for the 5-minute bucket starting at bucket_start, or None if not served yet."""
    from app.strategy.three_candle_engine import CandleData

    payload = {
        "exchange": exchange,
        "symboltoken": str(token),
        "interval": "FIVE_MINUTE",
        "fromdate": _ist_minute(bucket_start),
        "todate": _ist_minute(bucket_start + timedelta(minutes=5)),
    }
    res = adapter._smartapi_request(CANDLE_PATH, payload=payload, method="POST", timeout=REQUEST_TIMEOUT_SECONDS)
    if not isinstance(res, dict) or not res.get("status"):
        return None
    for row in res.get("data") or []:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        ts = _parse_ts(row[0])
        if ts is None or ts.astimezone(timezone.utc) != bucket_start.astimezone(timezone.utc):
            continue
        return CandleData(
            open=Decimal(str(row[1])),
            high=Decimal(str(row[2])),
            low=Decimal(str(row[3])),
            close=Decimal(str(row[4])),
            timestamp=bucket_start,
            volume=int(row[5]) if len(row) > 5 and row[5] is not None else 0,
        )
    return None


def hold_for_official_candle(
    user_id: str,
    side: str,
    token: str,
    tick_candle: Any,
    closing_tick: Any,
    apply: Callable[[Any, Any], None],
) -> None:
    """Hold the leg, fetch the official candle on a worker, then apply it and replay held ticks.

    apply(candle, tick) is called once with the candle and the tick that closed the bucket, then
    with candle=None for every tick that arrived meanwhile, in arrival order.
    """
    gate = leg_gate(user_id, side)
    with gate.lock:
        gate.pending = True
        gate.held = []

    def _run() -> None:
        candle = None
        source = ""
        started = time.monotonic()
        try:
            time.sleep(FIRST_FETCH_DELAY_SECONDS)
            while True:
                try:
                    adapter = _live_adapter(user_id)
                    if adapter is None:
                        source = "ticks (Angel One not connected)"
                        break
                    candle = fetch_official_candle(adapter, token, tick_candle.timestamp)
                    if candle is not None:
                        source = "angel_one"
                        break
                except Exception as exc:
                    logger.warning("Official candle fetch failed for %s %s: %s", side, token, exc)
                if time.monotonic() - started + RETRY_INTERVAL_SECONDS > DEADLINE_SECONDS:
                    source = "ticks (Angel One candle not available in time)"
                    break
                time.sleep(RETRY_INTERVAL_SECONDS)
        finally:
            if candle is None:
                candle = tick_candle
                logger.warning(
                    "%s leg %s candle %s: using tick-built OHLC (%s)",
                    side, token, _ist_minute(tick_candle.timestamp), source or "error",
                )
            _release(gate, candle, closing_tick, apply, source or "ticks (error)")

    threading.Thread(target=_run, name=f"official-candle-{side}-{token}", daemon=True).start()


def _release(gate: LegGate, candle: Any, closing_tick: Any, apply: Callable[[Any, Any], None], source: str) -> None:
    gate.last_source = source
    try:
        apply(candle, closing_tick)
    except Exception:
        logger.exception("Applying official candle failed")
    # Replay the ticks that arrived during the fetch. The feed keeps holding new ticks until the
    # backlog is empty, so their order is preserved.
    while True:
        with gate.lock:
            if not gate.held:
                gate.pending = False
                return
            batch, gate.held = gate.held, []
        for held in batch:
            try:
                apply(None, held)
            except Exception:
                logger.exception("Replaying held tick failed")
