from __future__ import annotations

import hashlib
import logging
import re
import secrets
import smtplib
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Annotated
from uuid import uuid4
import time

import jwt
from argon2 import PasswordHasher, Type
from argon2.exceptions import VerificationError, VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi import status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.models import AuthRateLimitRecord, AuthSessionRecord, PasswordResetRecord, UserRecord
from app.core.config import get_settings
from app.db import get_db

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/auth", tags=["authentication"])
settings = get_settings()
hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2, type=Type.ID)
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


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


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _secret() -> str:
    secret = settings.auth_jwt_secret
    if len(secret) < 32:
        raise HTTPException(status_code=503, detail="Authentication is not configured. Set AUTH_JWT_SECRET to a random 32-character or longer value.")
    return secret


def _jwt(user: UserRecord, session_id: str, token_type: str, lifetime: timedelta, jti: str | None = None) -> str:
    now = _now()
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


def _cookies(response: Response, access: str, refresh: str, csrf: str) -> None:
    common = {"secure": settings.auth_cookie_secure, "samesite": settings.auth_cookie_samesite,
              "path": "/", "domain": None}
    response.set_cookie("nifty_access", access, httponly=True, max_age=settings.auth_access_minutes * 60, **common)
    response.set_cookie("nifty_refresh", refresh, httponly=True, max_age=settings.auth_refresh_days * 86400, **common)
    response.set_cookie("nifty_csrf", csrf, httponly=False, max_age=settings.auth_refresh_days * 86400, **common)
    response.set_cookie("nifty_logged_in", "1", httponly=False, max_age=settings.auth_refresh_days * 86400, **common)


def _clear_cookies(response: Response) -> None:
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


def _session_pair(db: Session, user: UserRecord) -> tuple[str, str]:
    sid, refresh_jti = str(uuid4()), str(uuid4())
    refresh = _jwt(user, sid, "refresh", timedelta(days=settings.auth_refresh_days), refresh_jti)
    db.add(AuthSessionRecord(id=sid, user_id=user.id, jti=refresh_jti, hashed_refresh_token=_digest(refresh),
                             expires_at=_now() + timedelta(days=settings.auth_refresh_days)))
    access = _jwt(user, sid, "access", timedelta(minutes=settings.auth_access_minutes))
    return access, refresh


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

    session_row = db.get(AuthSessionRecord, sid)
    user = db.get(UserRecord, sub)
    if not session_row or session_row.revoked_at or _expired(session_row.expires_at) or not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Authentication required")
    request.state.user_id = user.id
    db.info["user_id"] = user.id
    return user


@router.post("/signup", status_code=201)
def signup(body: SignUpBody, request: Request, db: Session = Depends(get_db)) -> dict:
    _rate_limit(db, "signup-ip", request.client.host if request.client else "unknown", 10)
    client_id, email = body.client_id.upper(), str(body.email).strip().lower()
    if db.scalar(select(UserRecord.id).where((UserRecord.client_id == client_id) | (UserRecord.email == email))):
        raise HTTPException(status_code=409, detail="Client ID or email is already registered")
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
    if not user or not valid or not user.is_active:
        raise HTTPException(status_code=401, detail="Client ID or password is incorrect")
    user.last_login_at = _now()
    access, refresh = _session_pair(db, user)
    db.commit()
    _cookies(response, access, refresh, secrets.token_urlsafe(32))
    return {"user": _public_user(user)}


@router.post("/refresh")
def refresh(request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    raw = request.cookies.get("nifty_refresh")
    if not raw:
        raise HTTPException(status_code=401, detail="Authentication required")
    claims = _decode(raw, "refresh")
    row = db.get(AuthSessionRecord, claims["sid"])
    if row and row.revoked_at:
        db.query(AuthSessionRecord).filter(AuthSessionRecord.user_id == row.user_id, AuthSessionRecord.revoked_at.is_(None)).update({"revoked_at": _now()})
        db.commit()
        _clear_cookies(response)
        raise HTTPException(status_code=401, detail="Session has expired. Sign in again.")
    user = db.get(UserRecord, claims["sub"])
    if not row or row.jti != claims["jti"] or row.hashed_refresh_token != _digest(raw) or _expired(row.expires_at) or not user or not user.is_active:
        _clear_cookies(response)
        raise HTTPException(status_code=401, detail="Authentication required")
    row.revoked_at = _now()
    access, new_refresh = _session_pair(db, user)
    _cookies(response, access, new_refresh, secrets.token_urlsafe(32))
    db.commit()
    return {"user": _public_user(user)}


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    raw = request.cookies.get("nifty_refresh")
    user_id = None
    if raw:
        try:
            claims = _decode(raw, "refresh")
            user_id = claims.get("sub")
            row = db.get(AuthSessionRecord, claims["sid"])
            if row:
                row.revoked_at = _now()
                db.commit()
        except HTTPException:
            pass

    # Clear user-scoped in-memory state on logout
    if user_id:
        try:
            from app.broker.registry import clear_user_broker_registry
            from app.strategy.user_strategy_registry import clear_user_strategy_engine
            clear_user_broker_registry(user_id)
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
    html_body = (
        f"<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;max-width:540px;margin:0 auto;padding:24px;border:1px solid #1f2937;border-radius:10px;background:#0d1117;color:#e2e8f0;'>"
        f"<h2 style='color:#a3e635;margin-top:0;'>Reset Your Password</h2>"
        f"<p>Hello <strong>{user.full_name}</strong>,</p>"
        f"<p>We received a request to reset your password for your <strong>NIFTY System Desk</strong> account.</p>"
        f"<div style='margin:28px 0;text-align:center;'>"
        f"<a href='{link}' style='background-color:#a3e635;color:#0f172a;font-weight:700;text-decoration:none;padding:12px 28px;border-radius:6px;display:inline-block;font-size:15px;'>Reset Password</a>"
        f"</div>"
        f"<p style='color:#94a3b8;font-size:13px;'>Or copy and paste this link in your browser:<br/><a href='{link}' style='color:#38bdf8;word-break:break-all;'>{link}</a></p>"
        f"<p style='color:#64748b;font-size:12px;margin-top:24px;border-top:1px solid #1f2937;padding-top:12px;'>This link expires in 15 minutes and can be used only once. If you did not request a password reset, you can safely ignore this email.</p>"
        f"</div>"
    )

    email_sent = _send_email(user.email, "Reset your NIFTY dashboard password", text_body, html_body)
    logger.info("Password reset token generated for %s (email_sent=%s, link=%s)", user.email, email_sent, link)

    if email_sent:
        return {
            "message": "Password reset instructions have been sent to your email. Please check your inbox and spam folder.",
            "email_sent": True,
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
    try:
        valid = hasher.verify(user.password_hash, body.current_password)
    except (VerifyMismatchError, VerificationError):
        valid = False
    if not valid:
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    user.password_hash = hasher.hash(body.new_password)
    db.query(AuthSessionRecord).filter(AuthSessionRecord.user_id == user.id, AuthSessionRecord.revoked_at.is_(None)).update({"revoked_at": _now()})
    db.commit()
    _clear_cookies(response)
    return {"message": "Password updated. Sign in again."}
