"""What the admin sees and may do: account requests, users, their results and the activity of everyone.

Queries here look across users on purpose, so they run on a session without a user (see app.db: the user
filter works on `session.info["user_id"]`). Figures of one user come from the same functions as that user's
own pages. Broker keys, passwords and the strategy are never returned.

The database is a long way from the browser and sometimes from the server, so nobody waits for it: everything
the pages need is read together, kept in memory and read again in the background (see `snapshot`). The page
gets it in one answer and works out every choice of user, mode and period by itself.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import db as app_db
from app.audit.models import SystemLogRecord
from app.audit.service import record_event
from app.auth.models import AuthSessionRecord, SignupRequestRecord, UserRecord

logger = logging.getLogger(__name__)

FRESH_SECONDS = 5.0    # this young: answered as it is
KEEP_SECONDS = 1800.0  # up to this old: answered at once and read again meanwhile; older: wait for a new one
MAX_TRADES = 500       # single trades sent with the board, newest first; older ones are asked for by day
_SUM = ("trades", "wins", "losses", "gross", "costs", "net")
_TRADE = ("id", "instrument", "quantity", "entry_price", "exit_price", "gross", "costs", "net", "exit_reason", "opened_at", "closed_at")


def everyone() -> Session:
    """A session that is not limited to one user."""
    return app_db.SessionLocal()


def _iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


def _real_users():
    # The account that owns data from before sign-in existed has no usable password.
    return select(UserRecord).where(func.length(UserRecord.password_hash) > 20)


# ------------------------------------------------------------------ account requests


def request_row(r: SignupRequestRecord, admins: dict[str, str]) -> dict[str, Any]:
    return {"id": r.id, "full_name": r.full_name, "client_id": r.client_id, "email": r.email, "status": r.status,
            "created_at": _iso(r.created_at), "decided_at": _iso(r.decided_at),
            "decided_by": admins.get(r.decided_by or "")}


def list_requests(s: Session, names: dict[str, str]) -> list[dict[str, Any]]:
    """Waiting ones first (oldest on top), then the last decisions. `names`: user id -> full name."""
    rows = list(s.scalars(select(SignupRequestRecord).order_by(
        (SignupRequestRecord.status == "pending").desc(), SignupRequestRecord.decided_at.desc(),
        SignupRequestRecord.created_at.desc()).limit(150)))
    waiting = sorted((r for r in rows if r.status == "pending"), key=lambda r: r.created_at)
    return [request_row(r, names) for r in (*waiting, *(r for r in rows if r.status != "pending"))]


def decide(request_id: str, admin: UserRecord, approve: bool) -> None:
    """Approve: the account is created with the details of the request. Each request is decided once."""
    with everyone() as s:
        r = s.scalar(select(SignupRequestRecord).where(SignupRequestRecord.id == request_id).with_for_update())
        if r is None:
            raise HTTPException(status_code=404, detail="This request does not exist.")
        if r.status != "pending":
            raise HTTPException(status_code=409, detail=f"This request was already {r.status}.")
        if approve:
            if s.scalar(select(UserRecord.id).where(or_(UserRecord.client_id == r.client_id, UserRecord.email == r.email))):
                raise HTTPException(status_code=409, detail="An account with this client ID or email already exists.")
            s.add(UserRecord(id=str(uuid4()), full_name=r.full_name, client_id=r.client_id, email=r.email,
                             password_hash=r.password_hash, is_active=True, is_email_verified=False, role="user"))
            r.password_hash = ""  # the account has it now
        r.status = "approved" if approve else "rejected"
        r.decided_at, r.decided_by = datetime.now(timezone.utc), admin.id
        _note(s, admin, f"account_request_{r.status}", f"Account request of {r.full_name} ({r.client_id}) {r.status}")
        try:
            s.commit()
        except IntegrityError as exc:
            s.rollback()
            raise HTTPException(status_code=409, detail="An account with this client ID or email already exists.") from exc


def _note(s: Session, admin: UserRecord, event: str, message: str) -> None:
    record_event(s, category="admin", event=event, message=message).user_id = admin.id


# ------------------------------------------------------------------ results


def results(s: Session) -> dict[str, dict[str, dict[str, dict]]]:
    """{user id: {"PAPER": {day: figures and trades}, "LIVE": {...}}}, as on each user's own P&L history.
    Read for everyone at once, so it takes two queries however many users there are."""
    from app.live_account import history
    from app.portfolio.service import closed_trades, trade_days

    paper: dict[str, list] = {}
    for t in s.scalars(closed_trades()):
        paper.setdefault(t.user_id or "", []).append(t)
    books: dict[str, dict[str, list]] = {}
    for r in s.scalars(select(history.LiveOrderBookRecord)):
        books.setdefault(r.user_id or "", {})[r.day] = history.trades_from_orders(json.loads(r.rows_json))
    return {uid: {"PAPER": {d["date"]: d for d in trade_days(paper.get(uid, []))[0]},
                  "LIVE": {d["date"]: d for d in history.trade_days(books.get(uid, {}))[0]}}
            for uid in {*paper, *books}}


# ------------------------------------------------------------------ everything, kept in memory


@dataclass
class Snapshot:
    started: float  # monotonic time at which the reading began
    users: list[dict[str, Any]]
    requests: list[dict[str, Any]]
    history: dict[str, dict[str, dict[str, dict]]]
    board: dict[str, Any] = field(default_factory=dict)


_SNAPSHOT: Optional[Snapshot] = None
_READ_LOCK = threading.Lock()   # one reading at a time; whoever waits for it uses its result
_BACKGROUND = threading.Lock()  # held while a background reading is on its way


def _read_now(asked: float) -> Snapshot:
    global _SNAPSHOT
    with _READ_LOCK:
        if _SNAPSHOT is not None and _SNAPSHOT.started > asked:
            return _SNAPSHOT  # read by someone else after this was asked for (never equal: the clock is coarse)
        started = time.monotonic()
        with everyone() as s:
            users = list_users(s)
            names = {u["id"]: u["full_name"] for u in users}
            # Trades from before sign-in existed belong to nobody who is listed.
            history = {uid: modes for uid, modes in results(s).items() if uid in names}
            snap = Snapshot(started, users, list_requests(s, names), history)
        snap.board = _board(snap)
        _SNAPSHOT = snap
        return snap


def warm() -> None:
    """Read everything again in the background, e.g. while an admin is still signing in."""
    if not _BACKGROUND.acquire(blocking=False):
        return

    def _run() -> None:
        try:
            _read_now(time.monotonic())
        except Exception as exc:
            logger.warning("Admin figures could not be read again: %s", exc)
        finally:
            _BACKGROUND.release()

    threading.Thread(target=_run, name="admin-board", daemon=True).start()


def snapshot(new: bool = False) -> Snapshot:
    """`new`: with everything that is in the database at this moment (after a change by the admin)."""
    now, snap = time.monotonic(), _SNAPSHOT
    if snap is not None and not new:
        age = now - snap.started
        if age < FRESH_SECONDS:
            return snap
        if age < KEEP_SECONDS:
            warm()
            return snap
    return _read_now(now)


def _trade_row(t: dict[str, Any], user_id: str, mode: str, date: str) -> dict[str, Any]:
    return {**{k: t[k] for k in _TRADE}, "user_id": user_id, "mode": mode, "date": date}


def _board(snap: Snapshot) -> dict[str, Any]:
    days, trades = [], []
    for uid, modes in snap.history.items():
        for mode, by_day in modes.items():
            for date, d in by_day.items():
                days.append({"user_id": uid, "mode": mode, "date": date, **{k: d[k] for k in _SUM}})
                trades += [_trade_row(t, uid, mode, date) for t in d["items"]]
    trades.sort(key=lambda t: t["closed_at"], reverse=True)
    return {"users": snap.users, "requests": snap.requests, "days": days, "trades": trades[:MAX_TRADES]}


def board(new: bool = False) -> dict[str, Any]:
    """All the admin pages need, in one answer. `age`: how many seconds old it is."""
    snap = snapshot(new)
    return {**snap.board, "age": round(time.monotonic() - snap.started, 1)}


def day_trades(mode: str, date: str, user_id: Optional[str] = None) -> list[dict[str, Any]]:
    out = []
    for uid, modes in snapshot().history.items():
        if user_id in (None, uid):
            out += [_trade_row(t, uid, mode, date) for t in modes[mode].get(date, {}).get("items", [])]
    return sorted(out, key=lambda t: t["closed_at"], reverse=True)


# ------------------------------------------------------------------ users


def list_users(s: Session) -> list[dict[str, Any]]:
    from app.broker.models import BrokerAccountConfigRecord as Broker
    from app.execution.live_state import real_exposure
    from app.execution.models import PaperPositionRecord
    from app.strategy.algo_state import AlgoRunStateRecord

    now = datetime.now(timezone.utc)
    users = list(s.scalars(_real_users().order_by(UserRecord.created_at)))
    running = set(s.scalars(select(AlgoRunStateRecord.user_id).where(AlgoRunStateRecord.running.is_(True))))
    brokers = {b.user_id: b for b in s.scalars(select(Broker).where(Broker.is_active_route.is_(True)))}
    paper = dict(s.execute(select(PaperPositionRecord.user_id, func.count()).where(PaperPositionRecord.status == "OPEN")
                           .group_by(PaperPositionRecord.user_id)).all())
    devices = dict(s.execute(select(AuthSessionRecord.user_id, func.count()).where(
        AuthSessionRecord.revoked_at.is_(None), AuthSessionRecord.expires_at > now).group_by(AuthSessionRecord.user_id)).all())
    out = []
    for u in users:
        b = brokers.get(u.id)
        live = bool(b is not None and b.live_trading_enabled)
        until = b.token_expiry if b is not None else None
        if until is not None and until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        out.append({
            "id": u.id, "full_name": u.full_name, "client_id": u.client_id, "email": u.email, "role": u.role,
            "is_active": u.is_active, "created_at": _iso(u.created_at), "last_login_at": _iso(u.last_login_at),
            "devices": int(devices.get(u.id, 0)), "algo_running": u.id in running, "mode": "LIVE" if live else "PAPER",
            "broker": None if b is None or not b.connected else "expired" if until is not None and until <= now else "connected",
            "broker_name": b.broker if b is not None else None,
            "open_positions": len(real_exposure(u.id)) if live else int(paper.get(u.id, 0)),
        })
    return out


def user_detail(user_id: str) -> dict[str, Any]:
    snap = snapshot()
    if not any(u["id"] == user_id for u in snap.users):
        raise HTTPException(status_code=404, detail="This user does not exist.")
    trades = {}
    for mode in ("PAPER", "LIVE"):
        days = snap.history.get(user_id, {}).get(mode, {})
        trades[mode] = [_trade_row(t, user_id, mode, date) for date in sorted(days, reverse=True) for t in days[date]["items"]][:20]
    return {"trades": trades, "activity": activity(user_id=user_id, limit=30)}


def _target(s: Session, user_id: str, admin: UserRecord) -> UserRecord:
    user = s.scalar(_real_users().where(UserRecord.id == user_id))
    if user is None:
        raise HTTPException(status_code=404, detail="This user does not exist.")
    if user.id == admin.id or user.role == "admin":
        raise HTTPException(status_code=409, detail="An admin account cannot be changed here.")
    return user


def _end_sessions(s: Session, user_id: str) -> int:
    return s.query(AuthSessionRecord).filter(AuthSessionRecord.user_id == user_id, AuthSessionRecord.revoked_at.is_(None)) \
        .update({"revoked_at": datetime.now(timezone.utc)})


def set_blocked(user_id: str, admin: UserRecord, blocked: bool) -> None:
    """Blocked: signed out everywhere, cannot sign in, the algo takes no new trades. A position that is
    open keeps its stop loss and target."""
    from app.auth.routes import _evict_auth_cache

    with everyone() as s:
        user = _target(s, user_id, admin)
        user.is_active = not blocked
        if blocked:
            _end_sessions(s, user_id)
        _note(s, admin, "user_blocked" if blocked else "user_unblocked",
              f"{user.full_name} ({user.client_id}) {'blocked' if blocked else 'unblocked'}")
        s.commit()
    _evict_auth_cache(user_id=user_id)
    if blocked and _algo_in_use(user_id):
        from app.risk.square_off import stop_user_algo

        with app_db.SessionLocal() as mine:
            mine.info["user_id"] = user_id
            stop_user_algo(mine, user_id, "BLOCKED_BY_ADMIN")


def _algo_in_use(user_id: str) -> bool:
    """Running, or loaded on this server (paused, perhaps holding a position)."""
    from app.strategy import user_strategy_registry as usr
    from app.strategy.algo_state import is_algo_running

    with usr._REGISTRY_LOCK:
        loaded = user_id in usr._user_strategy_engines or user_id in usr._user_side_engines
    return loaded or is_algo_running(user_id)


def sign_out_everywhere(user_id: str, admin: UserRecord) -> int:
    from app.auth.routes import _evict_auth_cache

    with everyone() as s:
        user = _target(s, user_id, admin)
        ended = _end_sessions(s, user_id)
        _note(s, admin, "user_signed_out", f"{user.full_name} ({user.client_id}) signed out on every device")
        s.commit()
    _evict_auth_cache(user_id=user_id)
    return ended


# ------------------------------------------------------------------ activity


def activity(user_id: Optional[str] = None, severity: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
    stmt = select(SystemLogRecord, UserRecord.full_name).outerjoin(UserRecord, UserRecord.id == SystemLogRecord.user_id)
    if user_id:
        stmt = stmt.where(SystemLogRecord.user_id == user_id)
    if severity:
        stmt = stmt.where(SystemLogRecord.severity == severity)
    with everyone() as s:
        rows = s.execute(stmt.order_by(SystemLogRecord.created_at.desc(), SystemLogRecord.id.desc()).limit(limit)).all()
    return [{"id": r.id, "at": _iso(r.created_at), "user": name, "severity": r.severity, "category": r.category,
             "event": r.event, "message": r.message, "instrument": r.instrument_identifier} for r, name in rows]
