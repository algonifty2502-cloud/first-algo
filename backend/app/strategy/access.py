"""The Strategy page opens with one PIN, the same for every user, chosen by the owner.

The PIN is the setting STRATEGY_PIN (Railway variables / .env), never in the code. Until it is set the page
stays locked for everyone. The right PIN gives this browser a signed cookie for a few minutes, which the
page renews while it is used. Without it no answer of the server contains candles, levels or rules of the
strategy (see hide_strategy); the algo itself runs on, locked or not.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import routes as auth
from app.auth.models import AuthRateLimitRecord, UserRecord
from app.db import get_db

router = APIRouter(prefix="/api/v1/strategy/access", tags=["strategy"], include_in_schema=False)

COOKIE = "nifty_strategy"
OPEN_MINUTES = 10
MIN_LENGTH = 4
WINDOW_SECONDS = 900
USER_TRIES = 5     # wrong PINs of one user in 15 minutes
ALL_TRIES = 40     # of all users together: the PIN is shared and anyone can make an account


def _pin() -> str:
    pin = auth.settings.strategy_pin.strip()
    return pin if len(pin) >= MIN_LENGTH else ""


def _mark() -> str:
    """Changes with the PIN, so a new PIN closes the page everywhere at once."""
    return hmac.new(auth._secret().encode(), f"strategy-pin:{_pin()}".encode(), hashlib.sha256).hexdigest()[:32]


def is_open(request: Request, user_id: str) -> bool:
    token = request.cookies.get(COOKIE)
    if not token or not _pin():
        return False
    try:
        claims = auth._decode(token, "strategy")
    except HTTPException:
        return False
    return claims["sub"] == user_id and hmac.compare_digest(str(claims["sid"]), _mark())


def require_open(request: Request, user: UserRecord = Depends(auth.require_authenticated_user)) -> None:
    if not is_open(request, user.id):
        raise HTTPException(status_code=403, detail="The strategy is locked. Enter the PIN on the Strategy page.")


def _give_cookie(response: Response, user: UserRecord) -> None:
    life = timedelta(minutes=OPEN_MINUTES)
    response.set_cookie(COOKIE, auth._jwt(user, _mark(), "strategy", life), httponly=True, path="/",
                        max_age=int(life.total_seconds()), secure=auth.settings.auth_cookie_secure,
                        samesite=auth.settings.auth_cookie_samesite)


def forget(response: Response) -> None:
    response.delete_cookie(COOKIE, path="/", httponly=True, secure=auth.settings.auth_cookie_secure,
                           samesite=auth.settings.auth_cookie_samesite)


class _Tries:
    """Wrong PINs of the last 15 minutes under one key."""

    def __init__(self, db: Session, name: str, limit: int) -> None:
        self.db, self.key, self.limit = db, auth._digest(f"strategy-pin:{name}"), limit
        self.row = db.get(AuthRateLimitRecord, self.key)
        if self.row and (auth._now() - auth._as_utc(self.row.window_started_at)).total_seconds() >= WINDOW_SECONDS:
            self.row.attempts, self.row.window_started_at = 0, auth._now()

    @property
    def left(self) -> int:
        return self.limit - (self.row.attempts if self.row else 0)

    def wrong(self) -> None:
        if self.row is None:
            self.row = AuthRateLimitRecord(key_hash=self.key, window_started_at=auth._now(), attempts=0)
            self.db.add(self.row)
        self.row.attempts += 1

    def clear(self) -> None:
        if self.row is not None:
            self.row.attempts = 0


class PinBody(BaseModel):
    pin: str = Field(min_length=1, max_length=64)


@router.get("")
def read_access(request: Request, user: UserRecord = Depends(auth.require_authenticated_user)) -> dict:
    return {"open": is_open(request, user.id), "configured": bool(_pin())}


@router.post("")
def open_strategy(body: PinBody, response: Response, user: UserRecord = Depends(auth.require_authenticated_user),
                  db: Session = Depends(get_db)) -> dict:
    if not _pin():
        raise HTTPException(status_code=503, detail="No PIN has been set on the server yet.")
    mine, everyone = _Tries(db, user.id, USER_TRIES), _Tries(db, "*", ALL_TRIES)
    if mine.left <= 0 or everyone.left <= 0:
        raise HTTPException(status_code=429, detail="Too many wrong PINs. Try again in 15 minutes.")
    if not hmac.compare_digest(body.pin.strip().encode(), _pin().encode()):
        mine.wrong()
        everyone.wrong()
        db.commit()
        more = f"{mine.left} {'try' if mine.left == 1 else 'tries'} left." if mine.left > 0 else "Try again in 15 minutes."
        raise HTTPException(status_code=403, detail=f"Wrong PIN. {more}")
    mine.clear()
    db.commit()
    _give_cookie(response, user)
    return {"open": True, "configured": True}


@router.post("/keep")
def keep_open(request: Request, response: Response, user: UserRecord = Depends(auth.require_authenticated_user)) -> dict:
    """The page is still being used: a few more minutes."""
    still = is_open(request, user.id)
    if still:
        _give_cookie(response, user)
    return {"open": still, "configured": bool(_pin())}


@router.delete("")
def lock_strategy(response: Response, _user: UserRecord = Depends(auth.require_authenticated_user)) -> dict:
    forget(response)
    return {"open": False, "configured": bool(_pin())}


_SETUPS = ("three_candle_setup", "ce_setup", "pe_setup")
_RULES = ("strategy_name", "entry_mapping", "entry_mapping_approved", "volume_rule", "setup_state", "status_message")
# Messages of a leg that say an order did not go through; they are shown to everyone.
_ORDER_TROUBLE = re.compile(
    r"rejected|blocked|not filled at|LIVE orders are handled|invalid\s*\(|live order failed|live .* unavailable"
    r"|insufficient available capital", re.IGNORECASE)


def hide_strategy(status: dict[str, Any]) -> dict[str, Any]:
    """The automation status without the strategy: only what the other pages need."""
    messages = [str((status.get(k) or {}).get("status_message") or "").strip() for k in _SETUPS]
    shown = {k: v for k, v in status.items() if k not in _SETUPS and k not in _RULES}
    shown["order_messages"] = list(dict.fromkeys(m for m in messages if m and _ORDER_TROUBLE.search(m)))
    return shown
