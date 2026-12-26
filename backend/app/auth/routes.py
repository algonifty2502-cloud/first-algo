from __future__ import annotations

import hashlib
import html
import logging
import re
import secrets
import smtplib
import threading
from datetime import UTC, datetime, time as dt_time, timedelta
from email.message import EmailMessage
from typing import Annotated
from uuid import uuid4
import time
from zoneinfo import ZoneInfo

import jwt
from argon2 import PasswordHasher, Type
from argon2.exceptions import VerificationError, VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi import status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.models import AuthRateLimitRecord, AuthSessionRecord, PasswordResetRecord, SignupRequestRecord, UserRecord
from app.core.config import get_settings
from app.db import get_db

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/auth", tags=["authentication"])
settings = get_settings()
hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2, type=Type.ID)
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
MARKET_TZ = ZoneInfo("Asia/Kolkata")
_AUTH_CACHE_TTL_SECONDS = 3.0
# A refresh token this new is kept instead of replaced, so tabs refreshing together all get the same one.
REFRESH_KEEP_SECONDS = 60
_AUTH_CACHE_LOCK = threading.Lock()
# Maps (sid, sub) -> (cached_at_monotonic, expires_at, created_at, user_snapshot_dict)
_AUTH_CACHE: dict[tuple[str, str], tuple[float, datetime, datetime, dict[str, object]]] = {}


def _evict_auth_cache(sid: str | None = None, user_id: str | None = None) -> None:
    with _AUTH_CACHE_LOCK:
        if sid is None and user_id is None:
            _AUTH_CACHE.clear()
            return
        stale = [
            key
            for key in _AUTH_CACHE
            if (sid is not None and key[0] == sid) or (user_id is not None and key[1] == user_id)
        ]
        for key in stale:
            _AUTH_CACHE.pop(key, None)


class SignUpBody(BaseModel):
    full_name: str = Field(min_length=2, max_length=120)
    client_id: str = Field(min_length=3, max_length=30, pattern=r"^[A-Za-z0-9_-]+$")
    email: EmailStr
    password: str = Field(min_length=12, max_length=256)

    @field_validator("full_name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = " ".join(value.split())
        if len(value) < 2:
            raise ValueError("Enter your full name")
        return value


class LoginBody(BaseModel):
    client_id: str = Field(min_length=1, max_length=30)
    password: str = Field(min_length=1, max_length=256)


class EmailBody(BaseModel):
    email: EmailStr


class TokenBody(BaseModel):
    token: str = Field(min_length=20, max_length=512)


class ResetBody(TokenBody):
    password: str = Field(min_length=12, max_length=256)


class PasswordChangeBody(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


def _now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _expired(value: datetime) -> bool:
    return _as_utc(value) <= _now()


def _next_ist_midnight_utc(now_utc: datetime | None = None) -> datetime:
    """Return the upcoming 12:00 AM IST midnight boundary converted to UTC."""
    cur = now_utc or _now()
    cur_ist = _as_utc(cur).astimezone(MARKET_TZ)
    next_midnight_ist = datetime.combine(cur_ist.date() + timedelta(days=1), dt_time.min, tzinfo=MARKET_TZ)
    return next_midnight_ist.astimezone(UTC)


def _same_ist_day(created_at: datetime | None, now_utc: datetime | None = None) -> bool:
    if created_at is None:
        return True
    cur = now_utc or _now()
    return _as_utc(created_at).astimezone(MARKET_TZ).date() == _as_utc(cur).astimezone(MARKET_TZ).date()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _secret() -> str:
    secret = settings.auth_jwt_secret
    if len(secret) < 32:
        raise HTTPException(status_code=503, detail="Authentication is not configured. Set AUTH_JWT_SECRET to a random 32-character or longer value.")
    return secret


def _jwt(user: UserRecord, session_id: str, token_type: str, lifetime: timedelta, jti: str | None = None,
         issued_at: datetime | None = None) -> str:
    now = issued_at or _now()
    return jwt.encode({"sub": user.id, "sid": session_id, "jti": jti or str(uuid4()), "typ": token_type,
                       "iss": settings.auth_issuer, "aud": settings.auth_audience,
                       "iat": now, "nbf": now, "exp": now + lifetime}, _secret(), algorithm="HS256")


def _decode(token: str, expected_type: str) -> dict:
    secret = _secret()
    try:
        claims = jwt.decode(token, secret, algorithms=["HS256"], issuer=settings.auth_issuer,
                            audience=settings.auth_audience, options={"require": ["sub", "sid", "jti", "typ", "exp", "iat"]})
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Authentication required") from exc
    if claims.get("typ") != expected_type:
        raise HTTPException(status_code=401, detail="Authentication required")
    return claims


def _public_user(user: UserRecord) -> dict:
    return {"id": user.id, "full_name": user.full_name, "client_id": user.client_id,
            "email": user.email, "role": user.role}


def _cookies(
    response: Response,
    access: str,
    refresh: str,
    csrf: str,
    session_expires_at: datetime | None = None,
) -> None:
    common = {"secure": settings.auth_cookie_secure, "samesite": settings.auth_cookie_samesite,
              "path": "/", "domain": None}
    day_max_age = (
        max(1, int((_as_utc(session_expires_at) - _now()).total_seconds()))
        if session_expires_at is not None
        else settings.auth_refresh_days * 86400
    )
    response.set_cookie("nifty_access", access, httponly=True, max_age=settings.auth_access_minutes * 60, **common)
    response.set_cookie("nifty_refresh", refresh, httponly=True, max_age=day_max_age, **common)
    response.set_cookie("nifty_csrf", csrf, httponly=False, max_age=day_max_age, **common)
    response.set_cookie("nifty_logged_in", "1", httponly=False, max_age=day_max_age, **common)


def _clear_cookies(response: Response) -> None:
    from app.strategy.access import forget

    forget(response)
    for key in ("nifty_access", "nifty_refresh", "nifty_csrf", "nifty_logged_in"):
        response.delete_cookie(key, path="/", secure=settings.auth_cookie_secure, httponly=key not in ("nifty_csrf", "nifty_logged_in"), samesite=settings.auth_cookie_samesite)


def _send_email(to: str, subject: str, body: str, html_body: str | None = None) -> bool:
    if not (settings.smtp_host and settings.smtp_from):
        logger.info("Email delivery skipped: SMTP_HOST or SMTP_FROM is not configured")
        return False
    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    if html_body:
        message.add_alternative(html_body, subtype="html")
    try:
        port = int(settings.smtp_port or 587)
        use_ssl = settings.smtp_use_ssl or port == 465
        if use_ssl:
            with smtplib.SMTP_SSL(settings.smtp_host, port, timeout=15) as server:
                if settings.smtp_username and settings.smtp_password:
                    server.login(settings.smtp_username, settings.smtp_password)
                server.send_message(message)
        else:
            with smtplib.SMTP(settings.smtp_host, port, timeout=15) as server:
                try:
                    server.starttls()
                except smtplib.SMTPNotSupportedError:
                    pass
                if settings.smtp_username and settings.smtp_password:
                    server.login(settings.smtp_username, settings.smtp_password)
                server.send_message(message)
        logger.info("Authentication email delivered successfully to %s", to)
        return True
    except Exception as exc:
        logger.error("Authentication email delivery failed to %s: %s", to, exc)
        return False


def _rate_limit(db: Session, scope: str, value: str, maximum: int, window_seconds: int = 900) -> None:
    key = _digest(f"{scope}:{value.strip().lower()}")
    now = _now()
    row = db.get(AuthRateLimitRecord, key)
    if row is None or (now - _as_utc(row.window_started_at)).total_seconds() >= window_seconds:
        if row is None:
            db.add(AuthRateLimitRecord(key_hash=key, window_started_at=now, attempts=1))
        else:
            row.window_started_at, row.attempts = now, 1
    else:
        row.attempts += 1
        if row.attempts > maximum:
            db.commit()
            raise HTTPException(status_code=429, detail="Too many requests. Try again later.")
    db.commit()


def _split_jti(jti: str) -> tuple[str, int, int]:
    """(login, number, issued at) of a refresh token id "login:number:issued"; older ids are number 0."""
    login, _, rest = jti.partition(":")
    number, _, issued = rest.partition(":")
    return (login, int(number), int(issued)) if number.isdigit() and issued.isdigit() else (jti, 0, 0)


def _refresh_token(user: UserRecord, row: AuthSessionRecord) -> str:
    """The session's current refresh token; the same text every time it is asked for."""
    issued_at = datetime.fromtimestamp(_split_jti(row.jti)[2], UTC)
    return _jwt(user, row.id, "refresh", _as_utc(row.expires_at) - issued_at, row.jti, issued_at)


def _access_token(user: UserRecord, row: AuthSessionRecord) -> str:
    left = max(timedelta(seconds=1), _as_utc(row.expires_at) - _now())
    return _jwt(user, row.id, "access", min(timedelta(minutes=settings.auth_access_minutes), left))


def _session_pair(db: Session, user: UserRecord) -> tuple[str, str, datetime]:
    """A new login. Every device has its own session; the user's other sessions are not touched."""
    now = _now()
    expires_at = min(now + timedelta(days=settings.auth_refresh_days), _next_ist_midnight_utc(now))
    row = AuthSessionRecord(id=str(uuid4()), user_id=user.id, jti=f"{uuid4().hex}:0:{int(now.timestamp())}",
                            hashed_refresh_token="", expires_at=expires_at)
    refresh = _refresh_token(user, row)
    row.hashed_refresh_token = _digest(refresh)
    db.add(row)
    return _access_token(user, row), refresh, expires_at


def _note_user(request: Request, db: Session, user: UserRecord) -> None:
    from app.strategy.access import is_open

    request.state.user_id = user.id
    db.info["user_id"] = user.id
    db.info["strategy_open"] = is_open(request, user.id)


async def require_authenticated_user(request: Request, db: Session = Depends(get_db)) -> UserRecord:
    token = request.cookies.get("nifty_access")
    if not token:
        auth_header = request.headers.get("authorization", "")
        token = auth_header.removeprefix("Bearer ") if auth_header.startswith("Bearer ") else ""
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")
    claims = _decode(token, "access")
    sid = claims.get("sid")
    sub = claims.get("sub")
    if not sid or not sub:
        raise HTTPException(status_code=401, detail="Authentication required")

    use_cache = bool(db.bind and db.bind.dialect.name != "sqlite")
    cache_key = (sid, sub)
    if use_cache:
        now_mono = time.monotonic()
        with _AUTH_CACHE_LOCK:
            cached = _AUTH_CACHE.get(cache_key)
        if cached and (now_mono - cached[0]) <= _AUTH_CACHE_TTL_SECONDS:
            _, exp_dt, created_dt, snap = cached
            if not _expired(exp_dt) and _same_ist_day(created_dt) and snap["is_active"]:
                user_obj = UserRecord(
                    id=str(snap["id"]),
                    full_name=str(snap["full_name"]),
                    client_id=str(snap["client_id"]),
                    email=str(snap["email"]),
                    password_hash="",
                    role=str(snap["role"]),
                    is_active=True,
                )
                _note_user(request, db, user_obj)
                return user_obj

    row = db.execute(
        select(AuthSessionRecord, UserRecord)
        .join(UserRecord, AuthSessionRecord.user_id == UserRecord.id)
        .where(AuthSessionRecord.id == sid, UserRecord.id == sub)
    ).first()
    session_row, user = row if row else (None, None)
    if (
        not session_row
        or session_row.revoked_at
        or _expired(session_row.expires_at)
        or not _same_ist_day(session_row.created_at)
        or not user
        or not user.is_active
    ):
        _evict_auth_cache(sid=sid, user_id=sub)
        raise HTTPException(status_code=401, detail="Daily session expired. Please sign in again.")

    if use_cache:
        with _AUTH_CACHE_LOCK:
            _AUTH_CACHE[cache_key] = (
                time.monotonic(),
                session_row.expires_at,
                session_row.created_at,
                {
                    "id": user.id,
                    "full_name": user.full_name,
                    "client_id": user.client_id,
                    "email": user.email,
                    "role": user.role,
                    "is_active": user.is_active,
                },
            )
    _note_user(request, db, user)
    return user


EMAIL_WAITING = "A request with this email is already pending. The admin has not approved it yet."
CLIENT_WAITING = "A request with this client ID is already pending. The admin has not approved it yet."


def _request_account(db: Session, body: SignUpBody, client_id: str, email: str) -> dict:
    """Leave the details for the admin. The same email or client ID can wait only once."""
    def _waiting() -> str | None:
        rows = db.scalars(select(SignupRequestRecord).where(
            SignupRequestRecord.status == "pending",
            (SignupRequestRecord.email == email) | (SignupRequestRecord.client_id == client_id))).all()
        return None if not rows else EMAIL_WAITING if any(r.email == email for r in rows) else CLIENT_WAITING

    already = _waiting()
    if already is None:
        db.add(SignupRequestRecord(full_name=body.full_name, client_id=client_id, email=email,
                                   password_hash=hasher.hash(body.password), status="pending", created_at=_now()))
        try:
            db.commit()
        except IntegrityError:  # the same request, sent twice at the same moment
            db.rollback()
            already = _waiting() or EMAIL_WAITING
    if already is not None:
        raise HTTPException(status_code=409, detail=already)
    return {"user": None, "pending": True, "verification_required": False,
            "message": "Your request was sent to the admin. You can sign in once it is approved."}


def _why_not_yet(db: Session, client_id: str, password: str) -> str | None:
    """No such account: does its owner (right password) have a request?"""
    row = db.scalar(select(SignupRequestRecord).where(SignupRequestRecord.client_id == client_id,
                                                      SignupRequestRecord.status != "approved")
                    .order_by((SignupRequestRecord.status == "pending").desc(), SignupRequestRecord.created_at.desc()).limit(1))
    try:
        if row is None or not hasher.verify(row.password_hash, password):
            return None
    except (VerifyMismatchError, VerificationError):
        return None
    if row.status == "pending":
        return "Your account request is still waiting for the admin's approval. You can sign in once it is approved."
    return "Your account request was not approved. Please contact the admin."


@router.post("/signup", status_code=201)
def signup(body: SignUpBody, request: Request, db: Session = Depends(get_db)) -> dict:
    _rate_limit(db, "signup-ip", request.client.host if request.client else "unknown", 10)
    client_id, email = body.client_id.upper(), str(body.email).strip().lower()
    if db.scalar(select(UserRecord.id).where((UserRecord.client_id == client_id) | (UserRecord.email == email))):
        raise HTTPException(status_code=409, detail="Client ID or email is already registered")
    if settings.signup_needs_approval:
        return _request_account(db, body, client_id, email)
    user = UserRecord(full_name=body.full_name, client_id=client_id, email=email,
                      password_hash=hasher.hash(body.password), is_active=True, is_email_verified=False, role="user")
    if settings.smtp_host and settings.smtp_from:
        raw = secrets.token_urlsafe(36)
        user.verification_token_hash = _digest(raw)
        user.verification_expires_at = _now() + timedelta(hours=24)
    db.add(user)
    db.commit()
    db.refresh(user)
    if user.verification_token_hash:
        link = f"{settings.frontend_url.rstrip('/')}/#verify={raw}"
        _send_email(email, "Verify your NIFTY dashboard account", f"Open this link to verify your email: {link}\nThe link expires in 24 hours.")
    return {"user": _public_user(user), "verification_required": bool(user.verification_token_hash),
            "message": "Account created. Sign in to continue."}


@router.post("/login")
def login(body: LoginBody, request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    ip = request.client.host if request.client else "unknown"
    _rate_limit(db, "login-ip", ip, 20)
    _rate_limit(db, "login-client", body.client_id, 8)
    user = db.scalar(select(UserRecord).where(UserRecord.client_id == body.client_id.upper()))
    valid = False
    if user:
        try:
            valid = hasher.verify(user.password_hash, body.password)
        except (VerifyMismatchError, VerificationError):
            valid = False
    if user is None:
        why = _why_not_yet(db, body.client_id.strip().upper(), body.password)
        if why:
            raise HTTPException(status_code=403, detail=why)
    elif valid and not user.is_active:
        raise HTTPException(status_code=403, detail="Your account is blocked. Please contact the admin.")
    if not user or not valid or not user.is_active:
        raise HTTPException(status_code=401, detail="Client ID or password is incorrect")
    user.last_login_at = _now()
    access, refresh, expires_at = _session_pair(db, user)
    db.commit()
    if user.role == "admin" and db.bind is not None and db.bind.dialect.name != "sqlite":
        from app.admin.service import warm

        warm()  # the admin pages open with their figures ready
    from app.strategy.access import forget

    forget(response)  # the Strategy page starts locked
    _cookies(response, access, refresh, secrets.token_urlsafe(32), session_expires_at=expires_at)
    return {"user": _public_user(user)}


@router.post("/refresh")
def refresh(request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    raw = request.cookies.get("nifty_refresh")
    if not raw:
        raise HTTPException(status_code=401, detail="Authentication required")
    claims = _decode(raw, "refresh")
    # Locked, so two tabs refreshing at the same moment are answered one after the other.
    row = db.get(AuthSessionRecord, claims["sid"], with_for_update=True)
    user = db.get(UserRecord, claims["sub"])
    if (
        not row
        or row.revoked_at
        or row.user_id != claims["sub"]
        or _expired(row.expires_at)
        or not _same_ist_day(row.created_at)
        or not user
        or not user.is_active
    ):
        _clear_cookies(response)
        raise HTTPException(status_code=401, detail="Daily session expired at 12:00 AM IST. Sign in again.")
    # The token before the current one is also good: another tab was a moment faster, or the answer with
    # the new token never reached the phone. An older one was copied: that ends this device's session
    # only, never the user's other devices.
    login_id, number, issued = _split_jti(row.jti)
    sent_login, sent_number, _ = _split_jti(claims["jti"])
    current = row.jti == claims["jti"] and row.hashed_refresh_token == _digest(raw)
    if not current and (sent_login != login_id or sent_number != number - 1):
        row.revoked_at = _now()
        db.commit()
        _evict_auth_cache(sid=row.id)
        _clear_cookies(response)
        raise HTTPException(status_code=401, detail="Session has expired. Sign in again.")
    new_refresh = raw
    now = int(_now().timestamp())
    if current and now - issued >= REFRESH_KEEP_SECONDS:
        row.jti = f"{login_id}:{number + 1}:{now}"
        new_refresh = _refresh_token(user, row)
        row.hashed_refresh_token = _digest(new_refresh)
    elif not current:
        new_refresh = _refresh_token(user, row)
    _cookies(response, _access_token(user, row), new_refresh, secrets.token_urlsafe(32), session_expires_at=row.expires_at)
    db.commit()
    return {"user": _public_user(user)}


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    raw_refresh = request.cookies.get("nifty_refresh")
    raw_access = request.cookies.get("nifty_access")
    if not raw_access:
        auth_header = request.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            raw_access = auth_header.removeprefix("Bearer ").strip()

    user_id = None
    session_id = None
    for token, kind in ((raw_refresh, "refresh"), (raw_access, "access")):
        if not token:
            continue
        try:
            claims = _decode(token, kind)
            user_id = user_id or claims.get("sub")
            session_id = session_id or claims.get("sid")
        except HTTPException:
            continue

    if session_id:
        _evict_auth_cache(sid=session_id, user_id=user_id)
        row = db.get(AuthSessionRecord, session_id)
        if row and not row.revoked_at:
            row.revoked_at = _now()
            db.commit()

    # Preserve connected multi-broker accounts across daily login resets and manual sign-outs;
    # broker connections stay active until the user explicitly disconnects them in Multi-Broker.
    if user_id:
        try:
            from app.strategy.user_strategy_registry import clear_user_strategy_engine
            clear_user_strategy_engine(user_id)
        except Exception:
            pass

    _clear_cookies(response)
    return {"message": "Signed out"}


@router.get("/me")
def me(user: UserRecord = Depends(require_authenticated_user)) -> dict:
    return {"user": _public_user(user)}


@router.post("/forgot-password")
def forgot_password(body: EmailBody, request: Request, db: Session = Depends(get_db)) -> dict:
    _rate_limit(db, "forgot-ip", request.client.host if request.client else "unknown", 15)
    _rate_limit(db, "forgot-email", str(body.email).strip().lower(), 10)
    email_clean = str(body.email).strip().lower()
    user = db.scalar(select(UserRecord).where(UserRecord.email == email_clean))
    if not user:
        return {"message": "If an account exists for that email, password reset instructions will be sent.", "email_sent": False}

    raw = secrets.token_urlsafe(36)
    db.add(PasswordResetRecord(user_id=user.id, hashed_reset_token=_digest(raw), expires_at=_now() + timedelta(minutes=15)))
    db.commit()

    link = f"{settings.frontend_url.rstrip('/')}/#reset={raw}"
    text_body = (
        f"Hello {user.full_name},\n\n"
        f"We received a request to reset your password for the NIFTY System Desk.\n\n"
        f"Open this link to reset your password:\n{link}\n\n"
        f"The link expires in 15 minutes and can be used once.\n\n"
        f"If you did not request this, you can safely ignore this email."
    )
    escaped_name = html.escape(user.full_name)
    html_body = (
        f"<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;max-width:540px;margin:0 auto;padding:24px;border:1px solid #1f2937;border-radius:10px;background:#0d1117;color:#e2e8f0;'>"
        f"<h2 style='color:#a3e635;margin-top:0;'>Reset Your Password</h2>"
        f"<p>Hello <strong>{escaped_name}</strong>,</p>"
        f"<p>We received a request to reset your password for your <strong>NIFTY System Desk</strong> account.</p>"
        f"<div style='margin:28px 0;text-align:center;'>"
        f"<a href='{link}' style='background-color:#a3e635;color:#0f172a;font-weight:700;text-decoration:none;padding:12px 28px;border-radius:6px;display:inline-block;font-size:15px;'>Reset Password</a>"
        f"</div>"
        f"<p style='color:#94a3b8;font-size:13px;'>Or copy and paste this link in your browser:<br/><a href='{link}' style='color:#38bdf8;word-break:break-all;'>{link}</a></p>"
        f"<p style='color:#64748b;font-size:12px;margin-top:24px;border-top:1px solid #1f2937;padding-top:12px;'>This link expires in 15 minutes and can be used only once. If you did not request a password reset, you can safely ignore this email.</p>"
        f"</div>"
    )

    email_sent = _send_email(user.email, "Reset your NIFTY dashboard password", text_body, html_body)
    logger.info("Password reset token generated for user_id=%s (email_sent=%s)", user.id, email_sent)

    if email_sent:
        return {
            "message": "Password reset instructions have been sent to your email. Please check your inbox and spam folder.",
            "email_sent": True,
        }

    if settings.app_env == "production":
        return {
            "message": "If an account exists for that email, password reset instructions will be sent.",
            "email_sent": False,
        }

    return {
        "message": "Password reset link generated successfully.",
        "email_sent": False,
        "reset_url": link,
        "notice": "Click the link below to set your new password directly.",
    }


@router.post("/reset-password")
def reset_password(body: ResetBody, response: Response, db: Session = Depends(get_db)) -> dict:
    row = db.scalar(select(PasswordResetRecord).where(PasswordResetRecord.hashed_reset_token == _digest(body.token)))
    if not row or row.used_at or _expired(row.expires_at):
        raise HTTPException(status_code=400, detail="Reset link is invalid or expired")
    user = db.get(UserRecord, row.user_id)
    if not user:
        raise HTTPException(status_code=400, detail="Reset link is invalid or expired")
    row.used_at = _now()
    user.password_hash = hasher.hash(body.password)
    db.query(AuthSessionRecord).filter(AuthSessionRecord.user_id == user.id, AuthSessionRecord.revoked_at.is_(None)).update({"revoked_at": _now()})
    db.commit()
    _evict_auth_cache(user_id=user.id)
    _clear_cookies(response)
    return {"message": "Password updated. Sign in with your new password."}


@router.post("/verify-email")
def verify_email(body: TokenBody, db: Session = Depends(get_db)) -> dict:
    user = db.scalar(select(UserRecord).where(UserRecord.verification_token_hash == _digest(body.token)))
    if not user or not user.verification_expires_at or _expired(user.verification_expires_at):
        raise HTTPException(status_code=400, detail="Verification link is invalid or expired")
    user.is_email_verified = True
    user.verification_token_hash = None
    user.verification_expires_at = None
    db.commit()
    return {"message": "Email verified. You can sign in."}


@router.post("/change-password")
def change_password(body: PasswordChangeBody, response: Response, user: UserRecord = Depends(require_authenticated_user), db: Session = Depends(get_db)) -> dict:
    db_user = db.get(UserRecord, user.id)
    if not db_user:
        raise HTTPException(status_code=401, detail="Authentication required")
    try:
        valid = hasher.verify(db_user.password_hash, body.current_password)
    except (VerifyMismatchError, VerificationError):
        valid = False
    if not valid:
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    db_user.password_hash = hasher.hash(body.new_password)
    db.query(AuthSessionRecord).filter(AuthSessionRecord.user_id == db_user.id, AuthSessionRecord.revoked_at.is_(None)).update({"revoked_at": _now()})
    db.commit()
    _evict_auth_cache(user_id=db_user.id)
    _clear_cookies(response)
    return {"message": "Password updated. Sign in again."}
