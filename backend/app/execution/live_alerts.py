"""Email the user when something in LIVE mode needs their eyes, also with the browser closed.

Uses the same mail settings as the password reset mails; without them nothing is sent. The mail goes
only to the user's own registered address, from a background thread, and the same problem is not
mailed again for a while.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from itertools import count
from typing import Optional
from uuid import uuid4
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

REPEAT_SECONDS = 900.0
MAX_PER_DAY = 40
_IST = ZoneInfo("Asia/Kolkata")
_LOCK = threading.Lock()
_LAST: dict[tuple[str, str], float] = {}
_COUNT: dict[tuple[str, str], int] = {}

# Log entries that are worth a mail. A BUY that did not fill or was refused costs nothing but matters.
MAILED_EVENTS = {
    "live_exit_rejected": "SELL not done - position still open",
    "live_order_rejected": "BUY not done",
    "live_order_status_unknown": "Angel One did not confirm a BUY",
    "live_entry_stray_fill_open": "Position without stop loss",
    "live_entry_stray_fill_closed": "Unexpected position sold",
    "live_position_recovered": "Position recovered",
    "live_cancel_too_late": "Order filled before cancel",
    "live_price_from_rest": "Live price feed is silent",
}


def _allowed(user_id: str, key: str) -> bool:
    now, day = time.monotonic(), datetime.now(_IST).date().isoformat()
    with _LOCK:
        last = _LAST.get((user_id, key))
        if last is not None and now - last < REPEAT_SECONDS:
            return False
        for old in [k for k in _COUNT if k[1] != day]:
            _COUNT.pop(old)
        if _COUNT.get((user_id, day), 0) >= MAX_PER_DAY:
            return False
        _LAST[(user_id, key)] = now
        _COUNT[(user_id, day)] = _COUNT.get((user_id, day), 0) + 1
        return True


def _send(user_id: str, subject: str, message: str) -> bool:
    from app import db as app_db
    from app.auth.models import UserRecord
    from app.auth.routes import _send_email

    with app_db.SessionLocal() as session:
        user = session.get(UserRecord, user_id)
        address = user.email if user is not None else None
    if not address:
        return False
    at = datetime.now(timezone.utc).astimezone(_IST).strftime("%d %b %Y, %H:%M:%S")
    return _send_email(address, f"LIVE algo: {subject}", f"{message}\n\nTime: {at} IST\n"
                       "Check the app and the Angel One app.")


def _mail_configured() -> bool:
    from app.core.config import get_settings

    s = get_settings()
    return bool(s.smtp_host and s.smtp_from)


def notify(user_id: Optional[str], subject: str, message: str, key: Optional[str] = None) -> bool:
    """Queue one mail. Returns whether it was queued (False: no mail settings, repeated
    too soon, or too many today)."""
    if not user_id or not _mail_configured() or not _allowed(user_id, key or subject):
        return False

    def _run() -> None:
        try:
            _send(user_id, subject, message)
        except Exception as exc:
            logger.warning("LIVE alert mail for %s failed: %s", user_id, exc)

    threading.Thread(target=_run, name="live-alert-mail", daemon=True).start()
    return True


# Shown on the page as a notice. Refused orders are not here: the page already reports them.
SHOWN_EVENTS = {
    "live_target_resting_failed": "error",
    "live_entry_resting_failed": "error",
    "live_entry_stray_fill_open": "error",
    "live_entry_stray_fill_closed": "error",
    "live_order_status_unknown": "error",
    "live_cancel_too_late": "error",
    "live_position_recovered": "info",
    "live_position_closed_outside": "info",
    "live_position_not_in_demat": "info",
    "live_price_from_rest": "error",
}
_NOTICES: dict[str, deque] = {}
_IDS = count(1)
_BOOT = uuid4().hex[:6]


def notices(user_id: Optional[str]) -> list[dict]:
    """The latest LIVE notices of this user (newest last)."""
    with _LOCK:
        return list(_NOTICES.get(user_id or "", ()))


def on_event(user_id: Optional[str], event: Optional[str], message: str, symbol: Optional[str] = None) -> None:
    """Called for every LIVE log entry; shows and mails the ones listed above."""
    if user_id and event in SHOWN_EVENTS:
        with _LOCK:
            _NOTICES.setdefault(user_id, deque(maxlen=10)).append({
                "id": f"{_BOOT}-{next(_IDS)}", "message": message, "tone": SHOWN_EVENTS[event],
                "at": datetime.now(timezone.utc).isoformat()})
    subject = MAILED_EVENTS.get(event or "")
    if subject:
        notify(user_id, subject, message, key=f"{event}|{symbol}")
