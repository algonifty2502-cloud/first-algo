"""One backend at a time sends LIVE orders.

The laptop and the server, or the old and the new container during a deploy, can run on the same
database at the same moment. Both would see the same breakout and both would send a real BUY. A row
in `live_trading_lease` names the backend allowed to trade LIVE; it renews the row every few seconds
and the others stay silent (their page works, their LIVE orders are refused).

  - A free or expired lease is taken by whoever asks first.
  - The hosted server (Railway) takes the lease over from any other machine.
  - A normal shutdown releases it at once; a crash frees it after LEASE_SECONDS.
  - If the database cannot be reached, the current owner keeps protecting its open positions.

Renewing runs only while someone trades LIVE on a weekday between WINDOW_START and WINDOW_END, so an
idle database can sleep. Outside that window the lease is taken on demand by a LIVE order.
"""
from __future__ import annotations

import logging
import os
import socket
import threading
import time
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Callable, Optional
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import DateTime, Integer, String, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from app import db as app_db
from app.db import Base

logger = logging.getLogger(__name__)

LEASE_SECONDS = 20.0
RENEW_SECONDS = 5.0
IDLE_CHECK_SECONDS = 5.0
WINDOW_START = dtime(9, 0)
WINDOW_END = dtime(15, 45)
_IST = ZoneInfo("Asia/Kolkata")
_ROW_ID = 1


class LiveTradingLeaseRecord(Base):
    __tablename__ = "live_trading_lease"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    owner_name: Mapped[str] = mapped_column(String(120), nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def _hosted() -> bool:
    return bool(os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_SERVICE_ID"))


def _any_live_user() -> bool:
    from app.broker import registry as broker_registry

    with broker_registry._REGISTRY_LOCK:
        regs = list(broker_registry._user_broker_registries.values())
    return any(r.is_live_trading_enabled() for r in regs)


class LiveLease:
    def __init__(self, engine=None, *, priority: Optional[int] = None, name: Optional[str] = None,
                 enforced: Optional[bool] = None) -> None:
        self._engine_override = engine
        self._enforced_override = enforced
        self.instance_id = uuid4().hex
        self.priority = (1 if _hosted() else 0) if priority is None else priority
        self.name = name or ("railway" if _hosted() else f"local:{socket.gethostname()}"[:120])
        self.holder: Optional[str] = None
        self._owned = False
        self._confirmed_at = 0.0  # monotonic time of the last successful renewal
        self._ever_checked = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.on_takeover: Optional[Callable[[], None]] = None

    # ------------------------------------------------------------------ state

    @property
    def enforced(self) -> bool:
        """A local SQLite database is never shared between servers."""
        if self._enforced_override is not None:
            return self._enforced_override
        return self._engine().dialect.name == "postgresql"

    def _engine(self):
        return self._engine_override if self._engine_override is not None else app_db.engine

    def is_owner(self) -> bool:
        """No database access: may this backend trade LIVE right now?"""
        return not self.enforced or self._owned

    def ensure_owner(self) -> bool:
        """Like is_owner(), but takes a free lease (one short database call) when nobody holds it."""
        if self.is_owner():
            return True
        self.renew()
        return self._owned

    # ------------------------------------------------------------------ database

    def renew(self) -> bool:
        """Take or extend the lease. Returns whether this backend owns it now."""
        with self._lock:
            was_owner, first = self._owned, not self._ever_checked
            now = datetime.now(timezone.utc)
            values = dict(owner_id=self.instance_id, owner_name=self.name, priority=self.priority,
                          expires_at=now + timedelta(seconds=LEASE_SECONDS))
            t = LiveTradingLeaseRecord.__table__
            try:
                with self._engine().begin() as conn:
                    got = conn.execute(
                        update(t).where(t.c.id == _ROW_ID, or_(
                            t.c.owner_id == self.instance_id,
                            t.c.expires_at < now,
                            t.c.priority < self.priority,
                        )).values(**values)
                    ).rowcount
                    if not got and conn.execute(select(t.c.id).where(t.c.id == _ROW_ID)).first() is None:
                        conn.execute(insert(t).values(id=_ROW_ID, **values))
                        got = 1
                    self.holder = self.name if got else conn.execute(
                        select(t.c.owner_name).where(t.c.id == _ROW_ID)).scalar()
            except IntegrityError:
                got = 0  # another backend inserted the first row at the same moment
            except Exception as exc:
                # Nobody else can take the lease through a database that is down: an owner stays owner.
                logger.warning("LIVE trading lease could not be renewed: %s", exc)
                return self._owned
            self._ever_checked = True
            self._owned = bool(got)
            if self._owned:
                self._confirmed_at = time.monotonic()
        if self._owned and not was_owner:
            logger.warning("This server (%s) now handles LIVE orders", self.name)
            if not first and self.on_takeover is not None:
                try:
                    self.on_takeover()
                except Exception:
                    logger.exception("Taking over LIVE trading failed")
        elif was_owner and not self._owned:
            logger.error("LIVE orders are now handled by another server (%s); this one stops trading LIVE", self.holder)
        return self._owned

    def release(self) -> None:
        with self._lock:
            if not self._owned or not self.enforced:
                return
            self._owned = False
            t = LiveTradingLeaseRecord.__table__
            try:
                with self._engine().begin() as conn:
                    conn.execute(update(t).where(t.c.id == _ROW_ID, t.c.owner_id == self.instance_id).values(
                        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1), priority=0))
            except Exception as exc:
                logger.warning("LIVE trading lease could not be released: %s", exc)

    # ------------------------------------------------------------------ background

    @staticmethod
    def in_window(now: Optional[datetime] = None) -> bool:
        from app.core.market_calendar import is_trading_day

        ist = (now or datetime.now(timezone.utc)).astimezone(_IST)
        return is_trading_day(ist.date()) and WINDOW_START <= ist.time() < WINDOW_END

    def start(self) -> None:
        if not self.enforced or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="live-trading-lease", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.release()

    def _loop(self) -> None:
        while not self._stop.is_set():
            wait = IDLE_CHECK_SECONDS
            try:
                if (self.in_window() and _any_live_user()) or self._owned:
                    if self.in_window() or self._holding_position():
                        self.renew()
                        wait = RENEW_SECONDS
                    else:
                        self.release()
            except Exception:
                logger.exception("LIVE trading lease check failed")
            self._stop.wait(wait)

    @staticmethod
    def _holding_position() -> bool:
        from app.execution.live_state import real_exposure
        from app.strategy import user_strategy_registry as usr

        with usr._REGISTRY_LOCK:
            users = list(usr._user_side_engines)
        return any(real_exposure(u) for u in users)


live_lease = LiveLease()
