from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.routes import dashboard_snapshot, health, root
from app.core.config import Settings
from app.db import Base
from app.main import app
from app.market_data.routes import live_data_provider_status
from app.strategy.routes import automation_status, start_automation
from fastapi import HTTPException
from app.broker.routes import broker_readiness, connect, enable_live_trading, disable_live_trading


def test_root_reports_safe_paper_only_state() -> None:
    assert root() == {
        "service": "NIFTY LL-LH Trading System",
        "stage": "development",
        "execution_mode": "paper_only",
    }


def test_health_checks_database_connection() -> None:
    engine = create_engine("sqlite+pysqlite://")
    try:
        with Session(engine) as session:
            result = health(session)
    finally:
        engine.dispose()

    assert result == {"status": "ok", "database": "connected"}


def test_health_route_is_registered() -> None:
    paths = app.openapi()["paths"]
    assert "/api/v1/health" in paths
    assert "/api/v1/strategy/patterns" in paths
    assert "/api/v1/options/session/contract" in paths
    assert "/api/v1/portfolio/summary" in paths
    assert "/api/v1/system/logs" in paths
    assert "/api/v1/market-data/provider/status" in paths
    assert "/api/v1/strategy/automation/status" in paths
    assert "/api/v1/strategy/automation/start" in paths
    assert "/api/v1/broker/motilal/status" in paths
    assert "/api/v1/broker/motilal/connect" in paths
    assert "/api/v1/broker/motilal/test-connection" in paths
    assert "/api/v1/broker/motilal/live/enable" in paths


def test_automation_status_reports_approved_rule_but_requires_live_data():
    status = automation_status()

    assert status["entry_mapping_approved"] is True
    assert status["volume_rule"]["lookback_completed_candles"] == 5
    assert status["volume_rule"]["multiplier"] == "1.0"
    assert status["live_data_connected"] is False
    assert status["start_enabled"] is False


def test_start_automation_fails_closed_without_live_provider():
    try:
        start_automation()
    except HTTPException as error:
        assert error.status_code == 409
        assert "LIVE DATA NOT CONNECTED" in error.detail
    else:
        raise AssertionError("automation must remain stopped without live data")


def test_broker_status_is_paper_only_and_does_not_expose_account_secrets():
    state = broker_readiness()
    assert state["connected"] is False
    assert state["execution_mode"] == "PAPER"
    assert state["live_trading_enabled"] is False
    assert state["live_order_calls_enabled"] is False
    assert state["account_id_masked"] is None
    assert any("OAuth" in item for item in state["blockers"])


def test_broker_live_actions_fail_closed_and_disable_returns_to_paper():
    for action in (connect, enable_live_trading):
        try:
            action()
        except HTTPException as error:
            assert error.status_code == 409
        else:
            raise AssertionError("broker action must remain blocked")
    assert disable_live_trading() == {"execution_mode": "PAPER", "live_trading_enabled": False}


def test_live_market_data_fails_closed_when_no_adapter_is_connected() -> None:
    status = live_data_provider_status()

    assert status.connected is False
    assert status.status == "disconnected"
    assert status.provider is None
    assert "no live market data api" in status.message.lower()


def test_postgres_url_uses_installed_psycopg_driver() -> None:
    settings = Settings(
        app_secret_key="test-only",
        database_url="postgresql://test-user:test-password@localhost/test-db",
    )

    assert settings.database_url.startswith("postgresql+psycopg://")


def test_dashboard_snapshot_returns_all_sections() -> None:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(bind=engine)
    try:
        with Session(engine) as session:
            snap = dashboard_snapshot(session)
    finally:
        engine.dispose()

    assert snap["health"] == {"status": "ok", "database": "connected"}
    assert "portfolio" in snap
    assert "account" in snap
    assert "risk" in snap
    assert "brokers" in snap
    assert "automation" in snap
    assert "feed_status" in snap
    assert isinstance(snap["expiries"], list) and len(snap["expiries"]) > 0


def test_angel_one_feed_status_resolves_simultaneous_ce_and_pe() -> None:
    from decimal import Decimal
    from app.market_data.angel_one_feed import angel_one_feed
    from app.market_data.routes import angel_one_feed_status
    from app.options.live_market_service import live_option_service

    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(bind=engine)
    live_exps = live_option_service.get_live_expiries(count=1)
    assert live_exps, "Expected real NFO expiry instruments"
    exp = live_exps[0].date
    ce_inst = live_option_service.find_nearest_contract(25500.0, exp, "CE")
    pe_inst = live_option_service.find_nearest_contract(25400.0, exp, "PE")
    assert ce_inst and pe_inst

    angel_one_feed.last_ltp[str(ce_inst["token"])] = Decimal("142.35")
    angel_one_feed.last_ltp[str(pe_inst["token"])] = Decimal("118.80")
    try:
        with Session(engine) as session:
            st = angel_one_feed_status(ce_strike=25500.0, pe_strike=25400.0, expiry=exp, db=session)
    finally:
        angel_one_feed.last_ltp.pop(str(ce_inst["token"]), None)
        angel_one_feed.last_ltp.pop(str(pe_inst["token"]), None)
        engine.dispose()

    assert st.ce_symbol == ce_inst["symbol"]
    assert st.pe_symbol == pe_inst["symbol"]
    assert st.ce_symbol.endswith("CE")
    assert st.pe_symbol.endswith("PE")
    assert st.ce_ltp == "142.35"
    assert st.pe_ltp == "118.80"


def test_login_with_stale_session_cookie_is_not_blocked_by_csrf() -> None:
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.db import get_db

    sqlite_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(sqlite_engine)
    factory = sessionmaker(bind=sqlite_engine, autoflush=False)

    def _override_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, cookies={"nifty_access": "stale-token", "nifty_refresh": "stale-refresh"})
        login_res = client.post("/api/v1/auth/login", json={"client_id": "UNKNOWN", "password": "wrong-password-123"})
        # Must reach auth login handler (401 invalid creds), never 403 CSRF lockout
        assert login_res.status_code == 401
        # Protected mutating endpoint with stale cookies and no matching X-CSRF-Token must still fail CSRF (403)
        protected_res = client.put("/api/v1/brokers/live/disable")
        assert protected_res.status_code == 403
        assert protected_res.json()["detail"] == "CSRF validation failed"
    finally:
        app.dependency_overrides.pop(get_db, None)
        sqlite_engine.dispose()
