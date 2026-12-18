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
    """Tests: forget held legs and cached official candles."""
    with _GATES_LOCK:
        _GATES.clear()
    with _CANDLE_CACHE_LOCK:
        _CANDLE_CACHE.clear()


def _is_live_session(adapter: Any) -> bool:
    return bool(
        adapter is not None
        and getattr(adapter, "_connected", False)
        and getattr(adapter, "_live_authenticated", False)
        and not str(getattr(adapter, "_jwt_token", "") or "").startswith("ao_sim_")
    )


def _live_adapter(user_id: str):
    """An authenticated Angel One session to read market candles with: the user's own, else any
    other connected user's (candles are the same market data for everyone). None if there is none."""
    from app.broker.base import BrokerType
    from app.broker import registry as broker_registry

    try:
        own = broker_registry.get_user_broker_registry(user_id).get_adapter(BrokerType.ANGEL_ONE)
    except Exception:
        own = None
    if _is_live_session(own):
        return own
    with broker_registry._REGISTRY_LOCK:
        registries = list(broker_registry._user_broker_registries.values())
    for reg in registries:
        try:
            adapter = reg.get_adapter(BrokerType.ANGEL_ONE)
        except Exception:
            continue
        if _is_live_session(adapter):
            return adapter
    return None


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


_CANDLE_CACHE: dict[tuple[str, str], Any] = {}
_CANDLE_CACHE_LOCK = threading.Lock()
_CANDLE_CACHE_MAX = 500


def _cached(token: str, bucket_start: datetime):
    with _CANDLE_CACHE_LOCK:
        return _CANDLE_CACHE.get((str(token), bucket_start.astimezone(timezone.utc).isoformat()))


def _remember(token: str, bucket_start: datetime, candle: Any) -> None:
    with _CANDLE_CACHE_LOCK:
        if len(_CANDLE_CACHE) >= _CANDLE_CACHE_MAX:
            for key in list(_CANDLE_CACHE)[: _CANDLE_CACHE_MAX // 2]:
                _CANDLE_CACHE.pop(key, None)
        _CANDLE_CACHE[(str(token), bucket_start.astimezone(timezone.utc).isoformat())] = candle


def official_candle_for(user_id: str, token: str, bucket_start: datetime):
    """The official candle for this bucket: from the shared cache (every user and leg on the same
    strike gets the same numbers, one Angel One call), else fetched once. None if not served yet."""
    hit = _cached(token, bucket_start)
    if hit is not None:
        return hit
    adapter = _live_adapter(user_id)
    if adapter is None:
        raise LookupError("no connected Angel One session")
    candle = fetch_official_candle(adapter, token, bucket_start)
    if candle is not None:
        _remember(token, bucket_start, candle)
    return candle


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
                    candle = official_candle_for(user_id, token, tick_candle.timestamp)
                    if candle is not None:
                        source = "angel_one"
                        break
                except LookupError:
                    source = "ticks (no Angel One session connected)"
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


# ----------------------------------------------------------------- open positions (PAPER)


def check_open_position_candle(user_id: str, side: str, engine: Any, token: str, tick_candle: Any) -> None:
    """PAPER: when a 5-minute bucket closes with a position open, check Angel One's official candle.
    Sampled LTP ticks can miss a short spike; if the official high reached the target (or the low
    broke the SL), the exit is taken at that level, as a resting exchange order would have done.
    LIVE needs no check: its target is a real LIMIT order at Angel One."""
    setup_id = engine.setup.setup_id

    def _run() -> None:
        candle = None
        started = time.monotonic()
        time.sleep(FIRST_FETCH_DELAY_SECONDS)
        while candle is None:
            try:
                candle = official_candle_for(user_id, token, tick_candle.timestamp)
            except LookupError:
                return  # no Angel One session: the ticks already did what they could
            except Exception as exc:
                logger.warning("Official candle fetch failed for %s %s: %s", side, token, exc)
            if candle is None:
                if time.monotonic() - started + RETRY_INTERVAL_SECONDS > DEADLINE_SECONDS:
                    return
                time.sleep(RETRY_INTERVAL_SECONDS)
        try:
            apply_candle_exit(user_id, side, engine, setup_id, candle)
        except Exception:
            logger.exception("Candle-close exit check failed for %s %s", user_id, side)

    threading.Thread(target=_run, name=f"candle-exit-{side}-{token}", daemon=True).start()


def apply_candle_exit(user_id: str, side: str, engine: Any, setup_id: str, candle: Any) -> Optional[str]:
    """Exit the open PAPER position if the official candle touched its target or broke its SL.
    Returns "TARGET" / "STOP_LOSS" when it did. Both in one candle: SL is assumed first (cautious).
    In the candle the position was bought in, only the target counts: a dip below the SL could have
    happened before the entry."""
    from app.execution.paper_bridge import handle_strategy_signals, is_paper_trading_mode
    from app.strategy.three_candle_engine import STATUS_MESSAGES, ThreeCandleState

    s = engine.setup
    if s.setup_id != setup_id or not s.has_active_position or s.state != ThreeCandleState.POSITION_OPEN:
        return None
    if not is_paper_trading_mode(user_id):
        return None
    entry_candle = s.c3_timestamp is not None and candle.timestamp <= s.c3_timestamp
    hit_sl = (not entry_candle) and s.stop_loss_level is not None and candle.low < s.stop_loss_level
    hit_target = s.target_level is not None and candle.high >= s.target_level
    if hit_sl:
        state, label = ThreeCandleState.STOP_LOSS_TRIGGERED, "STOP_LOSS"
    elif hit_target:
        state, label = ThreeCandleState.TARGET_TRIGGERED, "TARGET"
    else:
        return None
    s.state = state
    s.status_message = STATUS_MESSAGES[state]
    logger.warning("%s %s: official candle %s (H %s / L %s) hit %s; exiting at the level",
                   user_id, side, _ist_minute(candle.timestamp), candle.high, candle.low, label)
    handle_strategy_signals(engine, None, user_id=user_id, side=side)
    return label
