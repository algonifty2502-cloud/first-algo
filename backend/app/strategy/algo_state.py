"""
Persisted per-user "algo running" switch: the single source of truth for whether the algo runs.

  - Only "Start Algo" turns it ON.
  - "Pause Algo", Emergency Stop and the intraday square-off turn it OFF.
  - Sign-out, sign-in and server restart never change it: a running algo keeps running
    (and is resumed after a restart), a paused algo stays paused until started manually.
"""
from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable, Optional, TypeVar

from sqlalchemy import Boolean, DateTime, Integer, Numeric, String, UniqueConstraint, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app import db as app_db
from app.db import Base, TenantScopedMixin

logger = logging.getLogger(__name__)
T = TypeVar("T")


class AlgoRunStateRecord(TenantScopedMixin, Base):
    __tablename__ = "algo_run_state"
    __table_args__ = (UniqueConstraint("user_id", name="uq_algo_run_state_user"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    running: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ce_strike: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2), nullable=True)
    pe_strike: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2), nullable=True)
    expiry: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    ce_lots: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    pe_lots: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    stopped_reason: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


def _with_session(db: Optional[Session], user_id: str, fn: Callable[[Session], T]) -> T:
    if db is not None:
        db.info["user_id"] = user_id
        return fn(db)
    with app_db.SessionLocal() as session:
        session.info["user_id"] = user_id
        return fn(session)


def _get_record(session: Session, user_id: str) -> Optional[AlgoRunStateRecord]:
    return session.scalar(select(AlgoRunStateRecord).where(AlgoRunStateRecord.user_id == user_id))


def is_algo_running(user_id: Optional[str], db: Optional[Session] = None) -> bool:
    if not user_id:
        return False
    try:
        rec = _with_session(db, user_id, lambda s: _get_record(s, user_id))
        return bool(rec and rec.running)
    except Exception as exc:
        logger.warning("Could not read algo run state for %s: %s", user_id, exc)
        return False


def read_algo_start_params(user_id: str, db: Optional[Session] = None) -> dict[str, Any]:
    def _read(s: Session) -> dict[str, Any]:
        rec = _get_record(s, user_id)
        if rec is None:
            return {}
        return {
            "ce_strike": float(rec.ce_strike) if rec.ce_strike is not None else None,
            "pe_strike": float(rec.pe_strike) if rec.pe_strike is not None else None,
            "expiry": rec.expiry,
            "ce_lots": rec.ce_lots,
            "pe_lots": rec.pe_lots,
        }

    return _with_session(db, user_id, _read)


def set_algo_running(
    user_id: Optional[str],
    running: bool,
    db: Optional[Session] = None,
    *,
    reason: Optional[str] = None,
    ce_strike: Optional[float] = None,
    pe_strike: Optional[float] = None,
    expiry: Optional[str] = None,
    ce_lots: Optional[int] = None,
    pe_lots: Optional[int] = None,
) -> None:
    if not user_id:
        return

    def _write(s: Session) -> None:
        rec = _get_record(s, user_id)
        if rec is None:
            rec = AlgoRunStateRecord(user_id=user_id, running=False, ce_lots=1, pe_lots=1)
            s.add(rec)
        rec.running = running
        rec.stopped_reason = None if running else (reason or "PAUSED")
        if running:
            if ce_strike is not None:
                rec.ce_strike = Decimal(str(ce_strike))
            if pe_strike is not None:
                rec.pe_strike = Decimal(str(pe_strike))
            if expiry is not None:
                rec.expiry = expiry
            if ce_lots is not None:
                rec.ce_lots = int(ce_lots)
            if pe_lots is not None:
                rec.pe_lots = int(pe_lots)
        s.commit()

    try:
        _with_session(db, user_id, _write)
    except Exception:
        if db is not None:
            try:
                db.rollback()
            except Exception:
                pass
        raise


def sync_engines_with_run_state(user_id: Optional[str], db: Optional[Session] = None) -> bool:
    """Make every in-memory engine of the user follow the persisted switch; returns the switch."""
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines, get_user_strategy_engine

    running = is_algo_running(user_id, db)
    if not user_id:
        return running
    engines = [get_user_strategy_engine(user_id, db), *get_user_dual_strategy_engines(user_id, db).values()]
    for eng in engines:
        eng.setup.data_feed_valid = running
    return running


def resume_user_algo(user_id: str, db: Optional[Session] = None) -> bool:
    """
    Re-attach a running algo after a server restart: rebind the saved CE/PE strikes and
    subscribe their live tokens. Does nothing when the persisted switch is OFF.
    """
    from app.strategy.user_strategy_registry import bind_user_dual_contracts

    if not is_algo_running(user_id, db):
        return False
    params = read_algo_start_params(user_id, db)
    bindings = bind_user_dual_contracts(user_id=user_id, db=db, activate=True, **params)
    try:
        from app.market_data.angel_one_feed import MODE_LTP, angel_one_feed

        for side in ("CE", "PE"):
            tok = bindings.get(side, {}).get("token")
            if tok:
                angel_one_feed.subscribe(str(tok), exchange_type=2, mode=MODE_LTP)
    except Exception as exc:
        logger.warning("Could not subscribe resumed algo tokens for %s: %s", user_id, exc)
    sync_engines_with_run_state(user_id, db)
    logger.info("Resumed running algo for user %s", user_id)
    return True


def resume_all_running_algos() -> list[str]:
    """Server startup: resume every user whose algo was running before the restart."""
    with app_db.SessionLocal() as session:
        user_ids = [
            uid for uid in session.scalars(
                select(AlgoRunStateRecord.user_id).where(AlgoRunStateRecord.running.is_(True))
            )
            if uid
        ]
    resumed: list[str] = []
    for uid in user_ids:
        try:
            if resume_user_algo(uid):
                resumed.append(uid)
        except Exception as exc:
            logger.exception("Could not resume algo for user %s: %s", uid, exc)
    return resumed
