"""Watch that every strike the algo is bound to actually receives live ticks.

A strike change (auto-strike, a manual edit, a restart) subscribes the new contract on the Angel One
feed. If that contract still sends no tick for SILENCE_SECONDS during market hours, its
subscription is sent again (at most every RESUBSCRIBE_GAP_SECONDS) and a warning is written to
System & logs once per contract per day, so a leg can no longer sit for hours without data.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

SILENCE_SECONDS = 30.0
RESUBSCRIBE_GAP_SECONDS = 60.0
CHECK_EVERY_SECONDS = 5.0
NFO_EXCHANGE_TYPE = 2

_first_seen: dict[str, float] = {}
_last_resubscribe: dict[str, float] = {}
_warned: dict[str, date] = {}
_last_check = 0.0
_lock = threading.Lock()


def reset() -> None:
    """Tests only."""
    global _last_check
    with _lock:
        _first_seen.clear()
        _last_resubscribe.clear()
        _warned.clear()
        _last_check = 0.0


def _watched_tokens() -> dict[str, tuple[str, str, str]]:
    """token -> (user_id, side, symbol) for every leg that is running or holds a position."""
    from app.strategy.algo_state import enabled_sides
    from app.strategy.user_strategy_registry import get_active_dual_engine_contexts

    out: dict[str, tuple[str, str, str]] = {}
    for user_id, engines, bindings in get_active_dual_engine_contexts():
        sides_on = enabled_sides(user_id)
        for side, meta in bindings.items():
            eng = engines.get(side)
            tok = str(meta.get("token") or "")
            if not tok or tok in ("None", "SIM_OPT") or eng is None:
                continue
            active = (eng.setup.data_feed_valid and sides_on.get(side, True)) or eng.setup.has_active_position
            if active:
                out.setdefault(tok, (user_id, side, str(meta.get("symbol") or tok)))
    return out


def check(now: Optional[datetime] = None, force: bool = False) -> list[str]:
    """Resubscribe silent bound tokens. Cheap; meant to run from the NIFTY index tick. Returns the
    tokens that were resubscribed."""
    global _last_check
    from app.market_data.angel_one_feed import MODE_LTP, angel_one_feed
    from app.market_data.routes import _in_market_session

    mono = time.monotonic()
    with _lock:
        if not force and mono - _last_check < CHECK_EVERY_SECONDS:
            return []
        _last_check = mono
    now = now or datetime.now(timezone.utc)
    if not getattr(angel_one_feed, "connected", False) or not _in_market_session(now):
        return []

    resent: list[str] = []
    watched = _watched_tokens()
    tick_times = getattr(angel_one_feed, "last_tick_at_by_token", {})
    for tok, (user_id, side, symbol) in watched.items():
        with _lock:
            first = _first_seen.setdefault(tok, mono)
            last_sent = _last_resubscribe.get(tok, 0.0)
        last_tick = tick_times.get(tok)
        if last_tick is not None:
            if last_tick.tzinfo is None:
                last_tick = last_tick.replace(tzinfo=timezone.utc)
            silent_for = (now - last_tick).total_seconds()
        else:
            silent_for = mono - first
        if silent_for < SILENCE_SECONDS or mono - last_sent < RESUBSCRIBE_GAP_SECONDS:
            continue
        with _lock:
            _last_resubscribe[tok] = mono
        try:
            angel_one_feed.resubscribe(tok, exchange_type=NFO_EXCHANGE_TYPE, mode=MODE_LTP)
        except Exception as exc:
            logger.warning("Resubscribe of %s failed: %s", tok, exc)
            continue
        resent.append(tok)
        logger.warning("No live tick for %s %s (%s) for %.0fs: subscription sent again", side, symbol, tok, silent_for)
        today = now.date()
        with _lock:
            first_today = _warned.get(tok) != today
            _warned[tok] = today
        if first_today:
            threading.Thread(target=_record, args=(user_id, side, symbol, int(silent_for)), daemon=True).start()
    return resent


def _record(user_id: str, side: str, symbol: str, silent_for: int) -> None:
    try:
        from app import db as app_db
        from app.audit.service import record_event

        with app_db.SessionLocal() as s:
            s.info["user_id"] = user_id
            record_event(s, category="market_data", event="feed_token_resubscribed", severity="WARNING",
                         message=(f"No live tick for NIFTY {side} {symbol} for {silent_for}s; "
                                  "subscription sent to Angel One again."),
                         instrument_identifier=symbol, details={"side": side, "silent_seconds": silent_for})
            s.commit()
    except Exception as exc:
        logger.warning("Could not record feed resubscribe: %s", exc)
