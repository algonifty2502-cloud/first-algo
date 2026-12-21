"""Per-user saved static-IP proxy, kept apart from broker sessions (encrypted at rest)."""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.broker.crypto import decrypt_broker_session, encrypt_broker_session
from app.broker.models import UserProxySettingRecord


def _record(db: Session, user_id: str) -> Optional[UserProxySettingRecord]:
    return db.scalar(select(UserProxySettingRecord).where(UserProxySettingRecord.user_id == user_id))


def load_proxy(db: Session, user_id: Optional[str]) -> Optional[dict[str, Any]]:
    if not user_id:
        return None
    rec = _record(db, user_id)
    if rec is None:
        return None
    cfg = decrypt_broker_session(rec.encrypted_json)
    return cfg if cfg and cfg.get("host") else None


def has_saved_record(db: Session, user_id: Optional[str]) -> bool:
    return bool(user_id) and _record(db, user_id) is not None


def save_proxy(db: Session, user_id: str, cfg: dict[str, Any]) -> None:
    blob = encrypt_broker_session(dict(cfg))
    rec = _record(db, user_id)
    if rec is None:
        db.add(UserProxySettingRecord(user_id=user_id, encrypted_json=blob))
    else:
        rec.encrypted_json = blob
    db.commit()


def delete_proxy(db: Session, user_id: str) -> bool:
    rec = _record(db, user_id)
    if rec is None:
        return False
    db.delete(rec)
    db.commit()
    return True


def public_view(cfg: Optional[dict[str, Any]]) -> dict[str, Any]:
    """What the page may show: never the password itself."""
    if not cfg:
        return {"configured": False, "host": None, "port": None, "username": None, "has_password": False}
    return {
        "configured": True,
        "host": cfg.get("host"),
        "port": cfg.get("port"),
        "username": cfg.get("username") or "",
        "has_password": bool(cfg.get("password")),
    }
