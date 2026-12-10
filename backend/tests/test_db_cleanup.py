"""Nightly retention cleanup removes only old, unused rows and never what the live system reads."""
import itertools
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import Boolean, Date, DateTime, Integer, Numeric, String, create_engine, func, select
from sqlalchemy.pool import StaticPool

import app.auth.models  # noqa: F401
import app.audit.models  # noqa: F401
import app.daily_scanner.models  # noqa: F401
import app.market_data.models  # noqa: F401
import app.options.models  # noqa: F401
import app.strategy.models  # noqa: F401
from app.db import Base
from app.maintenance import db_cleanup as dc

NOW = datetime(2026, 12, 20, 19, 0, tzinfo=timezone.utc)  # 00:30 IST on 21 Dec
TODAY = date(2026, 12, 21)
_seq = itertools.count(1)


@pytest.fixture
def eng():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(Base.metadata.tables["app_users"].insert().values(
            id="u1", full_name="U", client_id="C1", email="u@example.com", password_hash="x", role="user", is_active=True,
        ))
    yield engine
    engine.dispose()


def _fill(table, **values):
    """A row with every required column filled; `values` override."""
    n = next(_seq)
    row = {}
    for col in table.columns:
        if col.name in values or col.nullable or col.default is not None or col.server_default is not None:
            continue
        if col.primary_key and isinstance(col.type, Integer):
            continue
        t = col.type
        if isinstance(t, Boolean):
            row[col.name] = False
        elif isinstance(t, DateTime):
            row[col.name] = NOW
        elif isinstance(t, Date):
            row[col.name] = TODAY
        elif isinstance(t, (Integer,)):
            row[col.name] = n
        elif isinstance(t, Numeric):
            row[col.name] = Decimal("1")
        elif isinstance(t, String):
            length = t.length or 32
            row[col.name] = f"v{n}"[:length]
        else:
            row[col.name] = f"v{n}"
    row.update(values)
    return row


def _insert(engine, name, **values):
    t = Base.metadata.tables[name]
    with engine.begin() as conn:
        conn.execute(t.insert().values(**_fill(t, **values)))


def _count(engine, name):
    t = Base.metadata.tables[name]
    with engine.connect() as conn:
        return conn.execute(select(func.count()).select_from(t)).scalar()


ALL = ["daily", "weekly", "monthly"]


def test_auth_tables_keep_recent_rows(eng):
    _insert(eng, "auth_sessions", user_id="u1", created_at=NOW - timedelta(days=3), expires_at=NOW)
    _insert(eng, "auth_sessions", user_id="u1", created_at=NOW - timedelta(hours=20), expires_at=NOW)
    _insert(eng, "auth_rate_limits", window_started_at=NOW - timedelta(days=2))
    _insert(eng, "auth_rate_limits", window_started_at=NOW - timedelta(minutes=5))
    _insert(eng, "password_reset_tokens", user_id="u1", expires_at=NOW - timedelta(days=2))
    _insert(eng, "password_reset_tokens", user_id="u1", expires_at=NOW + timedelta(minutes=10))
    report = dc.run_cleanup(eng, ALL, NOW)
    assert report["auth_sessions"] == 1 and _count(eng, "auth_sessions") == 1
    assert report["auth_rate_limits"] == 1 and _count(eng, "auth_rate_limits") == 1
    assert report["password_reset_tokens"] == 1 and _count(eng, "password_reset_tokens") == 1


def _contract(eng, symbol, expiry):
    _insert(eng, "option_contracts", instrument_identifier=symbol, option_type="CE", expiry=expiry,
            underlying="NIFTY", segment="OPTIONS")


def _snapshot(eng, sid, created_at, symbol):
    _insert(eng, "option_master_snapshots", snapshot_id=sid, user_id="u1", created_at=created_at, expiry=TODAY)
    _insert(eng, "option_master_entries", snapshot_id=sid, user_id="u1", instrument_identifier=symbol, is_atm=True)


def test_option_tables_keep_selected_and_live_contracts(eng):
    _contract(eng, "OLD_EXPIRED", TODAY - timedelta(days=20))
    _contract(eng, "EXPIRED_BUT_SELECTED", TODAY - timedelta(days=20))
    _contract(eng, "CURRENT", TODAY + timedelta(days=5))
    _snapshot(eng, "S_OLD", NOW - timedelta(days=5), "OLD_EXPIRED")
    _snapshot(eng, "S_OLD_SELECTED", NOW - timedelta(days=5), "EXPIRED_BUT_SELECTED")
    _snapshot(eng, "S_NEW", NOW - timedelta(hours=3), "CURRENT")
    # a recent selection that still points at an old snapshot
    _insert(eng, "selected_instruments", user_id="u1", session_date=TODAY, snapshot_id="S_OLD_SELECTED",
            instrument_identifier="EXPIRED_BUT_SELECTED")
    _insert(eng, "selected_instruments", user_id="u1", session_date=TODAY - timedelta(days=5), snapshot_id="S_NEW",
            instrument_identifier="CURRENT")

    report = dc.run_cleanup(eng, ALL, NOW)

    assert report["selected_instruments"] == 1
    assert report["option_master_snapshots"] == 1  # only S_OLD
    with eng.connect() as conn:
        snaps = {r[0] for r in conn.execute(select(Base.metadata.tables["option_master_snapshots"].c.snapshot_id))}
        entries = {r[0] for r in conn.execute(select(Base.metadata.tables["option_master_entries"].c.snapshot_id))}
        contracts = {r[0] for r in conn.execute(select(Base.metadata.tables["option_contracts"].c.instrument_identifier))}
    assert snaps == {"S_OLD_SELECTED", "S_NEW"} and entries == snaps
    assert contracts == {"EXPIRED_BUT_SELECTED", "CURRENT"}  # used / not expired contracts stay


def test_running_strategy_setups_are_never_removed(eng):
    old = NOW - timedelta(days=10)
    for state in ("POSITION_CLOSED", "INVALIDATED", "EXPIRED", "POSITION_OPEN", "IDLE", "ORDER_PENDING"):
        _insert(eng, "strategy_setups", setup_id=f"old-{state}", state=state, updated_at=old, created_at=old)
    _insert(eng, "strategy_setups", setup_id="new-closed", state="POSITION_CLOSED", updated_at=NOW, created_at=NOW)
    report = dc.run_cleanup(eng, ALL, NOW)
    assert report["strategy_setups"] == 3
    with eng.connect() as conn:
        left = {r[0] for r in conn.execute(select(Base.metadata.tables["strategy_setups"].c.setup_id))}
    assert left == {"old-POSITION_OPEN", "old-IDLE", "old-ORDER_PENDING", "new-closed"}


def test_logs_candles_and_scanner_retention(eng):
    _insert(eng, "market_candles", timestamp=NOW - timedelta(days=31), timeframe_minutes=5)
    _insert(eng, "market_candles", timestamp=NOW - timedelta(days=2), timeframe_minutes=5)
    _insert(eng, "audit_events", created_at=NOW - timedelta(days=31), severity="INFO")
    _insert(eng, "audit_events", created_at=NOW - timedelta(days=1), severity="INFO")
    _insert(eng, "daily_scanner_audit_logs", action="SCAN", created_at=NOW - timedelta(days=40))
    _insert(eng, "daily_scanner_audit_logs", action=dc.SCANNER_RESET_MARKER, created_at=NOW - timedelta(days=400))
    _insert(eng, "daily_scanner_scan_jobs", status="COMPLETED", started_at=NOW - timedelta(days=40))
    _insert(eng, "daily_scanner_scan_jobs", status="COMPLETED", started_at=NOW - timedelta(days=3))
    _insert(eng, "daily_scanner_candles", candle_date=TODAY - timedelta(days=61))
    _insert(eng, "daily_scanner_candles", candle_date=TODAY - timedelta(days=30))
    _insert(eng, "daily_scanner_signals", signal_timestamp=NOW - timedelta(days=91))
    _insert(eng, "daily_scanner_signals", signal_timestamp=NOW - timedelta(days=10))

    report = dc.run_cleanup(eng, ALL, NOW)

    for name in ("market_candles", "audit_events", "daily_scanner_audit_logs", "daily_scanner_scan_jobs",
                 "daily_scanner_candles", "daily_scanner_signals"):
        assert report[name] == 1, name
        assert _count(eng, name) == 1, name
    with eng.connect() as conn:
        actions = {r[0] for r in conn.execute(select(Base.metadata.tables["daily_scanner_audit_logs"].c.action))}
    assert actions == {dc.SCANNER_RESET_MARKER}


def test_old_running_scan_job_is_kept(eng):
    _insert(eng, "daily_scanner_scan_jobs", status="RUNNING", started_at=NOW - timedelta(days=40))
    assert dc.run_cleanup(eng, ["weekly"], NOW)["daily_scanner_scan_jobs"] == 0
    assert _count(eng, "daily_scanner_scan_jobs") == 1


def test_groups_follow_daily_weekly_monthly_schedule():
    assert dc.due_groups({}, NOW) == ["daily", "weekly", "monthly"]
    ran = {"daily": NOW - timedelta(minutes=10), "weekly": NOW - timedelta(days=3), "monthly": NOW - timedelta(days=10)}
    assert dc.due_groups(ran, NOW) == []  # daily already ran tonight (00:20 IST)
    ran = {"daily": NOW - timedelta(days=1), "weekly": NOW - timedelta(days=7), "monthly": NOW - timedelta(days=30)}
    assert dc.due_groups(ran, NOW) == ["daily", "weekly", "monthly"]


def test_due_cleanup_runs_only_in_the_night_window_and_records_runs(eng):
    _insert(eng, "auth_rate_limits", window_started_at=NOW - timedelta(days=2))
    noon_ist = datetime(2026, 12, 21, 6, 30, tzinfo=timezone.utc)
    assert dc.run_due_cleanup(eng, noon_ist) is None
    assert _count(eng, "auth_rate_limits") == 1

    result = dc.run_due_cleanup(eng, NOW)
    assert result["groups"] == ["daily", "weekly", "monthly"]
    assert _count(eng, "auth_rate_limits") == 0
    assert dc.run_due_cleanup(eng, NOW + timedelta(minutes=5)) is None  # once per night
    with eng.connect() as conn:
        events = list(conn.execute(select(Base.metadata.tables["audit_events"].c.event)))
    assert ("db_cleanup",) in [tuple(e) for e in events]


def test_due_cleanup_waits_while_a_scan_is_running(eng):
    _insert(eng, "daily_scanner_scan_jobs", status="RUNNING", started_at=NOW)
    _insert(eng, "auth_rate_limits", window_started_at=NOW - timedelta(days=2))
    assert dc.run_due_cleanup(eng, NOW) is None
    assert _count(eng, "auth_rate_limits") == 1
