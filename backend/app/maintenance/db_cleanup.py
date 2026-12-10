"""
Nightly database retention cleanup.

Removes only data that no part of the application reads any more. Every rule keeps a safety
margin and never touches rows the live system depends on:

DAILY
  auth_sessions            created more than 2 days ago (a session is only valid on its own IST day)
  auth_rate_limits         window started more than 1 day ago (windows are 15 minutes)
  password_reset_tokens    expired or used more than 1 day ago (tokens live 15 minutes)
  selected_instruments     session_date more than 2 days before today (only today's is read)
  option_master_snapshots  created more than 2 days ago and not used by any selected_instruments
                           row (their option_master_entries go with them)
WEEKLY
  strategy_setups          finished (POSITION_CLOSED / INVALIDATED / EXPIRED) and untouched for
                           7 days; running setups are never removed
  market_candles           older than 30 days
  audit_events             older than 30 days
  daily_scanner_audit_logs older than 30 days, except the scanner's DAILY_SCANNER_RESET_V2 marker
  daily_scanner_scan_jobs  started more than 30 days ago and not RUNNING
MONTHLY
  option_contracts         expired more than 7 days ago and not used by any option_master_entries row
  daily_scanner_candles    candle_date more than 60 days ago (the scanner needs 30 days)
  daily_scanner_signals    generated more than 90 days ago

Each table is cleaned in its own transaction, so an error rolls back that table only.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import DateTime, String, and_, delete, exists, or_, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")

# Cleanup runs once per night inside this IST window: market closed, algo idle, no daily scan.
WINDOW_START = time(0, 5)
WINDOW_END = time(6, 0)

WEEKLY_EVERY = timedelta(days=7)
MONTHLY_EVERY = timedelta(days=30)

FINISHED_SETUP_STATES = ("POSITION_CLOSED", "INVALIDATED", "EXPIRED")
SCANNER_RESET_MARKER = "DAILY_SCANNER_RESET_V2"

# Postgres advisory lock id: only one server (laptop or Railway) cleans at a time.
_ADVISORY_LOCK_ID = 730_411_225


class DbMaintenanceRunRecord(Base):
    """When each cleanup group (daily / weekly / monthly) last completed."""

    __tablename__ = "db_maintenance_runs"

    job: Mapped[str] = mapped_column(String(32), primary_key=True)
    last_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


@dataclass(frozen=True)
class Rule:
    group: str  # "daily" | "weekly" | "monthly"
    table: str
    run: Callable[[Connection, datetime, date], int]


def _tables() -> dict[str, Any]:
    # Imported lazily so every model is registered on Base.metadata.
    import app.auth.models  # noqa: F401
    import app.audit.models  # noqa: F401
    import app.daily_scanner.models  # noqa: F401
    import app.market_data.models  # noqa: F401
    import app.options.models  # noqa: F401
    import app.strategy.models  # noqa: F401

    return Base.metadata.tables


def _count(result: Any) -> int:
    return int(result.rowcount or 0) if result.rowcount and result.rowcount > 0 else 0


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------
def _auth_sessions(conn: Connection, now: datetime, today: date) -> int:
    t = _tables()["auth_sessions"]
    return _count(conn.execute(delete(t).where(t.c.created_at < now - timedelta(days=2))))


def _auth_rate_limits(conn: Connection, now: datetime, today: date) -> int:
    t = _tables()["auth_rate_limits"]
    return _count(conn.execute(delete(t).where(t.c.window_started_at < now - timedelta(days=1))))


def _password_reset_tokens(conn: Connection, now: datetime, today: date) -> int:
    t = _tables()["password_reset_tokens"]
    cutoff = now - timedelta(days=1)
    return _count(conn.execute(delete(t).where(or_(t.c.expires_at < cutoff, t.c.used_at < cutoff))))


def _selected_instruments(conn: Connection, now: datetime, today: date) -> int:
    t = _tables()["selected_instruments"]
    return _count(conn.execute(delete(t).where(t.c.session_date < today - timedelta(days=2))))


def _option_master_snapshots(conn: Connection, now: datetime, today: date) -> int:
    tables = _tables()
    snaps = tables["option_master_snapshots"]
    entries = tables["option_master_entries"]
    selected = tables["selected_instruments"]
    in_use = exists().where(selected.c.snapshot_id == snaps.c.snapshot_id)
    old_ids = [
        row[0]
        for row in conn.execute(
            select(snaps.c.snapshot_id).where(snaps.c.created_at < now - timedelta(days=2), ~in_use)
        )
    ]
    removed = 0
    for i in range(0, len(old_ids), 500):
        batch = old_ids[i:i + 500]
        # Entries first (the database would cascade them too; explicit keeps every engine correct).
        conn.execute(delete(entries).where(entries.c.snapshot_id.in_(batch)))
        removed += _count(conn.execute(delete(snaps).where(snaps.c.snapshot_id.in_(batch))))
    return removed


def _strategy_setups(conn: Connection, now: datetime, today: date) -> int:
    t = _tables()["strategy_setups"]
    return _count(conn.execute(delete(t).where(
        t.c.state.in_(FINISHED_SETUP_STATES),
        t.c.updated_at < now - timedelta(days=7),
    )))


def _market_candles(conn: Connection, now: datetime, today: date) -> int:
    t = _tables()["market_candles"]
    return _count(conn.execute(delete(t).where(t.c.timestamp < now - timedelta(days=30))))


def _audit_events(conn: Connection, now: datetime, today: date) -> int:
    t = _tables()["audit_events"]
    return _count(conn.execute(delete(t).where(t.c.created_at < now - timedelta(days=30))))


def _scanner_audit_logs(conn: Connection, now: datetime, today: date) -> int:
    t = _tables()["daily_scanner_audit_logs"]
    return _count(conn.execute(delete(t).where(
        t.c.created_at < now - timedelta(days=30),
        t.c.action != SCANNER_RESET_MARKER,
    )))


def _scanner_scan_jobs(conn: Connection, now: datetime, today: date) -> int:
    t = _tables()["daily_scanner_scan_jobs"]
    return _count(conn.execute(delete(t).where(
        t.c.started_at < now - timedelta(days=30),
        t.c.status != "RUNNING",
    )))


def _option_contracts(conn: Connection, now: datetime, today: date) -> int:
    tables = _tables()
    contracts = tables["option_contracts"]
    entries = tables["option_master_entries"]
    in_use = exists().where(entries.c.instrument_identifier == contracts.c.instrument_identifier)
    old = [
        row[0]
        for row in conn.execute(
            select(contracts.c.instrument_identifier).where(
                contracts.c.expiry < today - timedelta(days=7), ~in_use
            )
        )
    ]
    removed = 0
    for i in range(0, len(old), 500):
        batch = old[i:i + 500]
        removed += _count(conn.execute(delete(contracts).where(contracts.c.instrument_identifier.in_(batch))))
    if old:
        _forget_ensured_contracts(old)
    return removed


def _scanner_candles(conn: Connection, now: datetime, today: date) -> int:
    t = _tables()["daily_scanner_candles"]
    return _count(conn.execute(delete(t).where(t.c.candle_date < today - timedelta(days=60))))


def _scanner_signals(conn: Connection, now: datetime, today: date) -> int:
    t = _tables()["daily_scanner_signals"]
    return _count(conn.execute(delete(t).where(t.c.signal_timestamp < now - timedelta(days=90))))


def _forget_ensured_contracts(symbols: list[str]) -> None:
    """A removed contract must be written again if it is ever bound (never true for expired ones)."""
    try:
        from app.strategy import user_strategy_registry as usr

        cache = getattr(usr, "_ENSURED_CONTRACTS", None)
        if cache:
            gone = set(symbols)
            for key in [k for k in cache if k[1] in gone]:
                cache.discard(key)
    except Exception:
        pass


# Order matters: selected_instruments before the snapshots they point to, snapshots (and their
# entries) before the contracts those entries point to.
RULES: tuple[Rule, ...] = (
    Rule("daily", "auth_sessions", _auth_sessions),
    Rule("daily", "auth_rate_limits", _auth_rate_limits),
    Rule("daily", "password_reset_tokens", _password_reset_tokens),
    Rule("daily", "selected_instruments", _selected_instruments),
    Rule("daily", "option_master_snapshots", _option_master_snapshots),
    Rule("weekly", "strategy_setups", _strategy_setups),
    Rule("weekly", "market_candles", _market_candles),
    Rule("weekly", "audit_events", _audit_events),
    Rule("weekly", "daily_scanner_audit_logs", _scanner_audit_logs),
    Rule("weekly", "daily_scanner_scan_jobs", _scanner_scan_jobs),
    Rule("monthly", "option_contracts", _option_contracts),
    Rule("monthly", "daily_scanner_candles", _scanner_candles),
    Rule("monthly", "daily_scanner_signals", _scanner_signals),
)


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------
def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _last_runs(conn: Connection) -> dict[str, datetime]:
    t = DbMaintenanceRunRecord.__table__
    return {row.job: _as_utc(row.last_run_at) for row in conn.execute(select(t.c.job, t.c.last_run_at))}


def _mark_run(engine: Engine, group: str, now: datetime) -> None:
    t = DbMaintenanceRunRecord.__table__
    with engine.begin() as conn:
        updated = conn.execute(t.update().where(t.c.job == group).values(last_run_at=now)).rowcount
        if not updated:
            conn.execute(t.insert().values(job=group, last_run_at=now))


def due_groups(last_runs: dict[str, datetime], now: datetime) -> list[str]:
    """Daily runs once per IST night; weekly every 7 days; monthly every 30 days."""
    today = now.astimezone(IST).date()
    groups: list[str] = []
    daily = last_runs.get("daily")
    if daily is None or daily.astimezone(IST).date() < today:
        groups.append("daily")
    weekly = last_runs.get("weekly")
    if weekly is None or now - weekly >= WEEKLY_EVERY - timedelta(hours=1):
        groups.append("weekly")
    monthly = last_runs.get("monthly")
    if monthly is None or now - monthly >= MONTHLY_EVERY - timedelta(hours=1):
        groups.append("monthly")
    return groups


def scan_running(conn: Connection) -> bool:
    t = _tables()["daily_scanner_scan_jobs"]
    return conn.execute(select(t.c.id).where(t.c.status == "RUNNING").limit(1)).first() is not None


def run_cleanup(engine: Engine, groups: list[str], now: Optional[datetime] = None) -> dict[str, Any]:
    """Run the rules of the given groups. Returns {table: rows removed} (or an error message)."""
    now = _as_utc(now or datetime.now(timezone.utc))
    today = now.astimezone(IST).date()
    report: dict[str, Any] = {}
    for rule in RULES:
        if rule.group not in groups:
            continue
        try:
            with engine.begin() as conn:  # one transaction per table
                report[rule.table] = rule.run(conn, now, today)
        except Exception as exc:  # that table rolls back; the others still run
            logger.exception("DB cleanup: %s failed", rule.table)
            report[rule.table] = f"error: {exc}"[:300]
    return report


def run_due_cleanup(engine: Engine, now: Optional[datetime] = None, *, force: bool = False) -> Optional[dict[str, Any]]:
    """
    Clean whatever is due, if it is the nightly window and nothing is busy.
    Returns the report, or None when nothing ran.
    """
    now = _as_utc(now or datetime.now(timezone.utc))
    local = now.astimezone(IST)
    if not force and not (WINDOW_START <= local.time() < WINDOW_END):
        return None

    is_pg = engine.dialect.name == "postgresql"
    lock_conn = engine.connect() if is_pg else None
    try:
        if lock_conn is not None:
            got = lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _ADVISORY_LOCK_ID}).scalar()
            lock_conn.commit()
            if not got:
                return None
        with engine.connect() as conn:
            groups = due_groups(_last_runs(conn), now)
            if not groups:
                return None
            if scan_running(conn):
                logger.info("DB cleanup postponed: a daily scanner scan is running")
                return None
        report = run_cleanup(engine, groups, now)
        for group in groups:
            failed = [r.table for r in RULES if r.group == group and isinstance(report.get(r.table), str)]
            if not failed:
                _mark_run(engine, group, now)
        _log_report(engine, groups, report)
        return {"groups": groups, "removed": report}
    finally:
        if lock_conn is not None:
            try:
                lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _ADVISORY_LOCK_ID})
                lock_conn.commit()
            except Exception:
                pass
            lock_conn.close()


def _log_report(engine: Engine, groups: list[str], report: dict[str, Any]) -> None:
    total = sum(v for v in report.values() if isinstance(v, int))
    errors = {k: v for k, v in report.items() if isinstance(v, str)}
    message = f"Nightly DB cleanup ({', '.join(groups)}): removed {total} old rows"
    if errors:
        message += f"; {len(errors)} table(s) skipped after an error"
    logger.info("%s %s", message, report)
    try:
        from app.audit.models import SystemLogRecord

        with engine.begin() as conn:
            conn.execute(SystemLogRecord.__table__.insert().values(
                category="maintenance",
                severity="WARNING" if errors else "INFO",
                event="db_cleanup",
                message=message[:500],
                details={"groups": groups, "removed": report},
                user_id=None,
            ))
    except Exception as exc:
        logger.warning("DB cleanup: could not write the audit entry: %s", exc)


class DbCleanupScheduler:
    """Checks once a minute; does the night's cleanup once inside the IST window."""

    def __init__(self, interval_seconds: float = 60.0) -> None:
        self.interval_seconds = interval_seconds
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="db-cleanup", daemon=True)
        self._thread.start()
        logger.info("Nightly DB cleanup scheduler started (window %s-%s IST)", WINDOW_START, WINDOW_END)

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        from app.db import engine

        while not self._stop.wait(self.interval_seconds):
            try:
                run_due_cleanup(engine)
            except Exception:
                logger.exception("Nightly DB cleanup iteration failed")


db_cleanup_scheduler = DbCleanupScheduler()
