"""What the admin sees and may do: account requests, users, their results and the activity of everyone.

Queries here look across users on purpose, so they run on a session without a user (see app.db: the user
filter works on `session.info["user_id"]`). Figures of one user come from the same functions as that user's
own pages, on a session that belongs to them. Broker keys, passwords and the strategy are never returned.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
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

RESULTS_SECONDS = 20.0  # a user's trade history is worked out again after this long
_RESULTS: Optional[tuple[float, dict[str, dict[str, dict[str, dict]]]]] = None
_RESULTS_LOCK = threading.Lock()
_SUM = ("trades", "wins", "losses", "gross", "costs", "net")
_MONEY = ("gross", "costs", "net")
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


def list_requests() -> list[dict[str, Any]]:
    """Waiting ones first (oldest on top), then the last decisions."""
    with everyone() as s:
        waiting = list(s.scalars(select(SignupRequestRecord).where(SignupRequestRecord.status == "pending")
                                 .order_by(SignupRequestRecord.created_at)))
        done = list(s.scalars(select(SignupRequestRecord).where(SignupRequestRecord.status != "pending")
                              .order_by(SignupRequestRecord.decided_at.desc()).limit(50)))
        names = dict(s.execute(select(UserRecord.id, UserRecord.full_name)
                               .where(UserRecord.id.in_({r.decided_by for r in done if r.decided_by}))).all())
        return [request_row(r, names) for r in (*waiting, *done)]


def pending_count(s: Optional[Session] = None) -> int:
    if s is None:
        with everyone() as own:
            return pending_count(own)
    return int(s.scalar(select(func.count(SignupRequestRecord.id)).where(SignupRequestRecord.status == "pending")) or 0)


def decide(request_id: str, admin: UserRecord, approve: bool) -> dict[str, Any]:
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
        return request_row(r, {admin.id: admin.full_name})


def _note(s: Session, admin: UserRecord, event: str, message: str) -> None:
    record_event(s, category="admin", event=event, message=message).user_id = admin.id


# ------------------------------------------------------------------ results


def _add(total: dict[str, Any], day: dict[str, Any]) -> None:
    for k in _SUM:
        total[k] = total.get(k, Decimal(0)) + Decimal(str(day[k]))


def _plain(total: dict[str, Any]) -> dict[str, Any]:
    out = {k: int(total.get(k, 0)) for k in ("trades", "wins", "losses")}
    out.update({k: str(Decimal(total.get(k, 0)).quantize(Decimal("0.01"))) for k in _MONEY})
    decided = out["wins"] + out["losses"]
    out["win_rate"] = round(out["wins"] * 100 / decided, 2) if decided else None
    return out


def results(s: Session) -> dict[str, dict[str, dict[str, dict]]]:
    """{user id: {"PAPER": {day: figures and trades}, "LIVE": {...}}}, as on each user's own P&L history.
    Read for everyone at once, so it takes two queries however many users there are."""
    global _RESULTS
    with _RESULTS_LOCK:
        hit = _RESULTS
    if hit is not None and time.monotonic() - hit[0] < RESULTS_SECONDS:
        return hit[1]
    from app.live_account import history
    from app.portfolio.service import closed_trades, trade_days

    paper: dict[str, list] = {}
    for t in s.scalars(closed_trades()):
        paper.setdefault(t.user_id or "", []).append(t)
    books: dict[str, dict[str, list]] = {}
    for r in s.scalars(select(history.LiveOrderBookRecord)):
        books.setdefault(r.user_id or "", {})[r.day] = history.trades_from_orders(json.loads(r.rows_json))
    out = {uid: {"PAPER": {d["date"]: d for d in trade_days(paper.get(uid, []))[0]},
                 "LIVE": {d["date"]: d for d in history.trade_days(books.get(uid, {}))[0]}}
           for uid in {*paper, *books}}
    with _RESULTS_LOCK:
        _RESULTS = (time.monotonic(), out)
    return out


def _since(days: int) -> str:
    from app.live_account.service import IST

    return "" if days <= 0 else (datetime.now(IST).date() - timedelta(days=days - 1)).isoformat()


MAX_TRADES = 500


def overview(mode: str, days: int, user_id: Optional[str] = None, day: Optional[str] = None) -> dict[str, Any]:
    """The results of one user or of all together: of one `day`, else of the last `days` (0 = all time)."""
    with everyone() as s:
        everybody, history, waiting = list_users(s), results(s), pending_count(s)
    chosen = next((u for u in everybody if u["id"] == user_id), None) if user_id else None
    if user_id and chosen is None:
        raise HTTPException(status_code=404, detail="This user does not exist.")
    users = [u for u in everybody if u["role"] != "admin"]  # an admin account does not trade
    first = _since(days)
    total: dict[str, Any] = {}
    per_day: dict[str, dict[str, Any]] = {}
    people, trades = [], []
    for u in [chosen] if chosen else everybody:
        mine: dict[str, Any] = {}
        for date, d in history.get(u["id"], {}).get(mode, {}).items():
            if date == day if day else date >= first:
                for bucket in (mine, total, per_day.setdefault(date, {})):
                    _add(bucket, d)
                trades += [{**{k: t[k] for k in _TRADE}, "date": date, "user": u["full_name"]} for t in d["items"]]
        if u["role"] == "admin" and not mine:
            continue
        people.append({"id": u["id"], "full_name": u["full_name"], "client_id": u["client_id"], **_plain(mine)})
    people.sort(key=lambda p: (p["trades"] == 0, -Decimal(p["net"])))
    trades.sort(key=lambda t: t["closed_at"], reverse=True)
    return {
        "choices": [{"id": u["id"], "full_name": u["full_name"], "client_id": u["client_id"]} for u in users],
        "user": chosen,
        "users": {"total": len(users), "blocked": sum(not u["is_active"] for u in users),
                  "signed_in": sum(u["devices"] > 0 for u in users),
                  "algo_running": sum(u["algo_running"] for u in users), "live": sum(u["mode"] == "LIVE" for u in users),
                  "open_positions": sum(u["open_positions"] for u in users)},
        "pending_requests": waiting,
        "result": _plain(total),
        "daily": [{"date": d, **_plain(per_day[d])} for d in sorted(per_day)],
        "people": people,
        "trades": trades[:MAX_TRADES],
        "trades_left_out": max(0, len(trades) - MAX_TRADES),
    }


# ------------------------------------------------------------------ users


def list_users(s: Optional[Session] = None) -> list[dict[str, Any]]:
    if s is None:
        with everyone() as own:
            return list_users(own)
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
    with everyone() as s:
        user = next((u for u in list_users(s) if u["id"] == user_id), None)
        if user is None:
            raise HTTPException(status_code=404, detail="This user does not exist.")
        mine, recent = results(s).get(user_id, {}), activity(user_id=user_id, limit=30, s=s)
    modes = {}
    for mode in ("PAPER", "LIVE"):
        days = mine.get(mode, {})
        total: dict[str, Any] = {}
        for d in days.values():
            _add(total, d)
        trades = [t for date in sorted(days, reverse=True) for t in days[date]["items"]][:20]
        modes[mode] = {"total": _plain(total), "trades": trades}
    return {"user": user, "results": modes, "activity": recent}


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
    if blocked:
        from app.risk.square_off import stop_user_algo

        with app_db.SessionLocal() as mine:
            mine.info["user_id"] = user_id
            stop_user_algo(mine, user_id, "BLOCKED_BY_ADMIN")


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


def activity(user_id: Optional[str] = None, severity: Optional[str] = None, limit: int = 100,
             s: Optional[Session] = None) -> list[dict[str, Any]]:
    if s is None:
        with everyone() as own:
            return activity(user_id, severity, limit, own)
    stmt = select(SystemLogRecord, UserRecord.full_name).outerjoin(UserRecord, UserRecord.id == SystemLogRecord.user_id)
    if user_id:
        stmt = stmt.where(SystemLogRecord.user_id == user_id)
    if severity:
        stmt = stmt.where(SystemLogRecord.severity == severity)
    rows = s.execute(stmt.order_by(SystemLogRecord.created_at.desc(), SystemLogRecord.id.desc()).limit(limit)).all()
    return [{"id": r.id, "at": _iso(r.created_at), "user": name, "severity": r.severity, "category": r.category,
             "event": r.event, "message": r.message, "instrument": r.instrument_identifier} for r, name in rows]
