"""Watch the things a LIVE stop loss depends on: the Angel One login, the static-IP proxy, the feed.

The stop loss is a MARKET SELL sent by this server, so it can only work while these work. Once a
minute (in market hours, for users whose LIVE algo runs or holds a position) one small request goes
to Angel One through the user's proxy. A problem seen twice in a row is written to System & logs,
shown on the page and mailed; so is its end.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

CHECK_SECONDS = 60.0
RECHECK_SECONDS = 10.0      # after a first failure
LOOP_SECONDS = 5.0
FEED_SILENT_SECONDS = 60.0

_LOCK = threading.Lock()
_NEXT: dict[str, float] = {}
_FAILURES: dict[tuple[str, str], int] = {}
_PROBLEM: dict[str, dict[str, dict[str, Any]]] = {}   # user -> kind -> {message, since}


def reset() -> None:
    """Tests only."""
    with _LOCK:
        for store in (_NEXT, _FAILURES, _PROBLEM):
            store.clear()


def problems(user_id: Optional[str]) -> list[dict[str, Any]]:
    """What is wrong right now, for the page."""
    with _LOCK:
        return [{"kind": k, **v} for k, v in (_PROBLEM.get(user_id or "") or {}).items()]


def clear(user_id: Optional[str], kind: str) -> None:
    with _LOCK:
        _FAILURES.pop((user_id or "", kind), None)
        (_PROBLEM.get(user_id or "") or {}).pop(kind, None)


def _note(user_id: str, kind: str, problem: Optional[str], needed: int = 2) -> None:
    from app.execution import live_alerts
    from app.execution.live_resting import _record

    with _LOCK:
        current = _PROBLEM.setdefault(user_id, {})
        known = kind in current
        if problem is None:
            _FAILURES.pop((user_id, kind), None)
            current.pop(kind, None)
        else:
            _FAILURES[(user_id, kind)] = _FAILURES.get((user_id, kind), 0) + 1
            if known:
                current[kind]["message"] = problem
            elif _FAILURES[(user_id, kind)] >= needed:
                current[kind] = {"message": problem, "since": datetime.now(timezone.utc).isoformat()}
        started = problem is not None and not known and kind in current
    if started:
        text = f"{problem} The stop loss cannot work until this is fixed."
        logger.error("LIVE health (%s) for %s: %s", kind, user_id, problem)
        _record(user_id, f"live_{kind}_problem", text, "ERROR")
        live_alerts.notify(user_id, "Connection problem - stop loss at risk", text, key=f"health|{kind}")
    elif problem is None and known:
        _record(user_id, f"live_{kind}_ok", f"Angel One {kind} works again.", "INFO")
        live_alerts.notify(user_id, "Connection works again", f"Angel One {kind} works again.", key=f"health-ok|{kind}")


def _feed_problem(user_id: str) -> Optional[str]:
    from app.market_data.angel_one_feed import NIFTY_NSE_TOKEN, angel_one_feed

    if angel_one_feed.simulated:
        return "The live price feed is not running (only simulated prices)."
    if not angel_one_feed.connected:
        return f"The live price feed is not connected ({angel_one_feed.last_error or 'reconnecting'})."
    last = angel_one_feed.last_tick_at_by_token.get(NIFTY_NSE_TOKEN) or angel_one_feed.last_tick_at
    if last is not None:
        silent = (datetime.now(timezone.utc) - last).total_seconds()
        if silent > FEED_SILENT_SECONDS:
            return f"The live price feed sent no price for {silent:.0f} seconds."
    return None


def check_user(user_id: str, adapter: Any) -> None:
    problem = adapter.session_problem() if hasattr(adapter, "session_problem") else None
    _note(user_id, "login", problem)
    _note(user_id, "feed", _feed_problem(user_id))
    with _LOCK:
        failing = any(u == user_id for u, _k in _FAILURES)
        _NEXT[user_id] = time.monotonic() + (RECHECK_SECONDS if failing else CHECK_SECONDS)


def check_all(now: Optional[datetime] = None) -> None:
    from app.execution.live_resting import _live_route
    from app.execution.live_state import real_exposure
    from app.market_data.routes import _in_market_session
    from app.strategy import user_strategy_registry as usr

    if not _in_market_session(now or datetime.now(timezone.utc)):
        return
    with usr._REGISTRY_LOCK:
        users = {u: list(e.values()) for u, e in usr._user_side_engines.items() if u != "__default__"}
    for user_id, engines in users.items():
        if not any(e.setup.data_feed_valid for e in engines) and not real_exposure(user_id):
            with _LOCK:
                _PROBLEM.pop(user_id, None)
            continue
        with _LOCK:
            due = time.monotonic() >= _NEXT.get(user_id, 0.0)
        if not due:
            continue
        reg, adapter = _live_route(user_id)
        if reg is None:
            continue
        try:
            check_user(user_id, adapter)
        except Exception:
            logger.exception("LIVE health check failed for %s", user_id)


class LiveMonitor:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="live-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(LOOP_SECONDS):
            try:
                check_all()
            except Exception:
                logger.exception("LIVE monitor pass failed")


live_monitor = LiveMonitor()
