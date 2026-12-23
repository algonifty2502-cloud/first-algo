"""
Persisted per-user "algo running" switch: the single source of truth for whether the algo runs.

  - Only "Start Algo" turns it ON.
  - "Pause Algo", Emergency Stop and the intraday square-off turn it OFF.
  - Sign-out, sign-in and server restart never change it: a running algo keeps running
    (and is resumed after a restart), a paused algo stays paused until started manually.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable, Optional, TypeVar

from sqlalchemy import Boolean, DateTime, Integer, Numeric, String, UniqueConstraint, false, func, select, true
from sqlalchemy.orm import Mapped, Session, mapped_column

from app import db as app_db
from app.db import Base, TenantScopedMixin

logger = logging.getLogger(__name__)

# The running flag is polled on every status / feed request; keep a short-lived copy so each poll
# does not pay a database round trip. Start / Pause / square-off update it immediately.
_RUNNING_CACHE_TTL_SECONDS = 2.0
_RUNNING_CACHE: dict[str, tuple[float, bool]] = {}
_RUNNING_CACHE_LOCK = threading.Lock()


def _cacheable(session: Session) -> bool:
    bind = session.get_bind() if session is not None else None
    return bind is not None and bind.dialect.name != "sqlite"


def _remember_running(user_id: str, running: bool) -> None:
    with _RUNNING_CACHE_LOCK:
        _RUNNING_CACHE[user_id] = (time.monotonic(), running)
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
    # Which legs the algo trades: CE only, PE only, or both (default).
    ce_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    pe_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    # Auto-strike: move the leg's strike to ATM +/- 100 when it turns ITM (OFF by default).
    ce_auto_strike: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    pe_auto_strike: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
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
    with _RUNNING_CACHE_LOCK:
        cached = _RUNNING_CACHE.get(user_id)
    if cached is not None and (time.monotonic() - cached[0]) < _RUNNING_CACHE_TTL_SECONDS:
        return cached[1]

    def _read(s: Session) -> tuple[bool, bool]:
        rec = _get_record(s, user_id)
        return bool(rec and rec.running), _cacheable(s)

    try:
        running, cacheable = _with_session(db, user_id, _read)
        if cacheable:
            _remember_running(user_id, running)
        return running
    except Exception as exc:
        logger.warning("Could not read algo run state for %s: %s", user_id, exc)
        return cached[1] if cached is not None else False  # keep the last known switch


def last_known_running(user_id: Optional[str]) -> bool:
    """The switch as last read, whatever its age. No database access."""
    with _RUNNING_CACHE_LOCK:
        cached = _RUNNING_CACHE.get(user_id or "")
    return bool(cached and cached[1])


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
        if _cacheable(s):
            _remember_running(user_id, running)

    try:
        _with_session(db, user_id, _write)
    except Exception:
        if db is not None:
            try:
                db.rollback()
            except Exception:
                pass
        raise


# Per-user CE / PE on-off switches. The live-feed thread reads them on every option tick, so
# they are kept in memory (single backend process) and written through to the database.
_SIDES_CACHE: dict[str, dict[str, bool]] = {}
_SIDES_LOCK = threading.Lock()
_BOTH_ON = {"CE": True, "PE": True}


def enabled_sides(user_id: Optional[str], db: Optional[Session] = None) -> dict[str, bool]:
    """{"CE": bool, "PE": bool}: which legs the user's algo trades. Both ON unless the user changed it."""
    if not user_id:
        return dict(_BOTH_ON)
    with _SIDES_LOCK:
        cached = _SIDES_CACHE.get(user_id)
    if cached is not None:
        return dict(cached)

    def _read(s: Session) -> dict[str, bool]:
        rec = _get_record(s, user_id)
        if rec is None:
            return dict(_BOTH_ON)
        return {"CE": bool(rec.ce_enabled), "PE": bool(rec.pe_enabled)}

    try:
        sides = _with_session(db, user_id, _read)
    except Exception as exc:
        # Unknown: trade neither leg until it can be read (asked again on the next tick), so a CE-only
        # user never gets a PE trade. Open positions keep their SL / target.
        logger.warning("Could not read CE/PE switches for %s: %s", user_id, exc)
        return {"CE": False, "PE": False}
    with _SIDES_LOCK:
        _SIDES_CACHE[user_id] = dict(sides)
    return dict(sides)


def set_enabled_sides(user_id: Optional[str], ce_enabled: bool, pe_enabled: bool, db: Optional[Session] = None) -> dict[str, bool]:
    """Persist the CE / PE switches. At least one leg must stay ON."""
    if not (ce_enabled or pe_enabled):
        raise ValueError("Select at least one of CE or PE.")
    sides = {"CE": bool(ce_enabled), "PE": bool(pe_enabled)}
    if not user_id:
        return sides

    def _write(s: Session) -> None:
        rec = _get_record(s, user_id)
        if rec is None:
            rec = AlgoRunStateRecord(user_id=user_id, running=False, ce_lots=1, pe_lots=1, stopped_reason="PAUSED")
            s.add(rec)
        rec.ce_enabled = sides["CE"]
        rec.pe_enabled = sides["PE"]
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
    with _SIDES_LOCK:
        _SIDES_CACHE[user_id] = dict(sides)
    return sides


# Per-user auto-strike switches, read on every NIFTY index tick: kept in memory, written through.
_AUTO_CACHE: dict[str, dict[str, bool]] = {}
_AUTO_LOCK = threading.Lock()
_BOTH_OFF = {"CE": False, "PE": False}


def auto_strike_sides(user_id: Optional[str], db: Optional[Session] = None) -> dict[str, bool]:
    """{"CE": bool, "PE": bool}: legs whose strike follows ATM automatically. Both OFF by default."""
    if not user_id:
        return dict(_BOTH_OFF)
    with _AUTO_LOCK:
        cached = _AUTO_CACHE.get(user_id)
    if cached is not None:
        return dict(cached)

    def _read(s: Session) -> dict[str, bool]:
        rec = _get_record(s, user_id)
        if rec is None:
            return dict(_BOTH_OFF)
        return {"CE": bool(rec.ce_auto_strike), "PE": bool(rec.pe_auto_strike)}

    try:
        sides = _with_session(db, user_id, _read)
    except Exception as exc:
        logger.warning("Could not read auto-strike switches for %s: %s", user_id, exc)
        return dict(_BOTH_OFF)
    with _AUTO_LOCK:
        _AUTO_CACHE[user_id] = dict(sides)
    return dict(sides)


def set_auto_strike(user_id: Optional[str], ce_auto: bool, pe_auto: bool, db: Optional[Session] = None) -> dict[str, bool]:
    sides = {"CE": bool(ce_auto), "PE": bool(pe_auto)}
    if not user_id:
        return sides

    def _write(s: Session) -> None:
        rec = _get_record(s, user_id)
        if rec is None:
            rec = AlgoRunStateRecord(user_id=user_id, running=False, ce_lots=1, pe_lots=1, stopped_reason="PAUSED")
            s.add(rec)
        rec.ce_auto_strike = sides["CE"]
        rec.pe_auto_strike = sides["PE"]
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
    with _AUTO_LOCK:
        _AUTO_CACHE[user_id] = dict(sides)
    return sides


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
    _start_live_checks(user_id)
    logger.info("Resumed running algo for user %s", user_id)
    return True


def unresumed_users() -> list[str]:
    """Users whose algo should run but has no engines / contracts in memory yet."""
    from app.strategy.user_strategy_registry import get_user_dual_bindings

    with app_db.SessionLocal() as session:
        running = list(session.scalars(select(AlgoRunStateRecord.user_id).where(AlgoRunStateRecord.running.is_(True))))
    return [uid for uid in running if uid and not get_user_dual_bindings(uid)]


def _start_live_checks(user_id: str) -> None:
    """LIVE: compare the restored state with Angel One's order book right away, not on the next setup."""
    from app.broker.registry import get_user_broker_registry
    from app.execution import live_resting

    try:
        if get_user_broker_registry(user_id).is_live_trading_enabled():
            live_resting.ensure_running()
    except Exception as exc:
        logger.warning("Could not start LIVE order checks for %s: %s", user_id, exc)


def users_with_real_positions() -> list[str]:
    """Users whose last saved setup of today still holds a position bought with a real order."""
    from datetime import timedelta, timezone

    from app.execution.live_state import _SIMULATED_ORDER_PREFIXES
    from app.strategy.models import StrategySetupRecord

    since = datetime.now(timezone.utc) - timedelta(hours=18)
    states = ("ORDER_PENDING", "POSITION_OPEN", "STOP_LOSS_TRIGGERED", "TARGET_TRIGGERED", "EXIT_ORDER_PENDING",
              "WAITING_FOR_THIRD_CANDLE_BREAKOUT")
    with app_db.SessionLocal() as session:
        rows = session.execute(
            select(StrategySetupRecord.user_id, StrategySetupRecord.order_id, StrategySetupRecord.state)
            .where(StrategySetupRecord.state.in_(states), StrategySetupRecord.created_at >= since,
                   StrategySetupRecord.instrument_id != "NIFTY", StrategySetupRecord.user_id.is_not(None))
        ).all()
    return list(dict.fromkeys(
        uid for uid, order_id, state in rows
        if state == "WAITING_FOR_THIRD_CANDLE_BREAKOUT" or (
            order_id and not str(order_id).startswith(_SIMULATED_ORDER_PREFIXES))))


def protect_paused_positions() -> list[str]:
    """After a restart a paused algo is not resumed, but a real position it holds needs its SL / target."""
    from app.broker.registry import get_user_broker_registry
    from app.market_data.angel_one_feed import MODE_LTP, angel_one_feed
    from app.strategy.user_strategy_registry import bind_user_dual_contracts

    done: list[str] = []
    for uid in users_with_real_positions():
        try:
            if is_algo_running(uid) or not get_user_broker_registry(uid).is_live_trading_enabled():
                continue
            for meta in bind_user_dual_contracts(user_id=uid, **read_algo_start_params(uid)).values():
                if meta.get("token"):
                    angel_one_feed.subscribe(str(meta["token"]), exchange_type=2, mode=MODE_LTP)
            sync_engines_with_run_state(uid)
            _start_live_checks(uid)
            done.append(uid)
        except Exception as exc:
            logger.exception("Could not restore the open position of paused user %s: %s", uid, exc)
    return done


def reload_live_users() -> None:
    """This server just took over LIVE trading from another one: its memory is old. Read the engines
    of every LIVE user again from the database and check them against Angel One."""
    from app.broker import registry as broker_registry
    from app.execution import live_resting
    from app.strategy.user_strategy_registry import clear_user_strategy_engine

    with broker_registry._REGISTRY_LOCK:
        users = [uid for uid, r in broker_registry._user_broker_registries.items() if r.is_live_trading_enabled()]
    for uid in users:
        with _RUNNING_CACHE_LOCK:
            _RUNNING_CACHE.pop(uid, None)
        live_resting.forget_user(uid)
        clear_user_strategy_engine(uid, force=True)
        try:
            resume_user_algo(uid)
        except Exception as exc:
            logger.exception("Could not reload LIVE user %s: %s", uid, exc)
    protect_paused_positions()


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
