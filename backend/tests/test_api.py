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


def test_list_orders_filters_by_ist_order_date(monkeypatch) -> None:
    from datetime import datetime, timezone
    from decimal import Decimal
    from fastapi import Request
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.auth import routes as auth_routes
    from app.db import get_db
    from app.execution.models import PaperOrderRecord

    monkeypatch.setattr(auth_routes.settings, "auth_cookie_secure", False)
    sqlite_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(sqlite_engine)
    factory = sessionmaker(bind=sqlite_engine, autoflush=False)

    def _override_db(request: Request = None):
        session = factory()
        if request is not None and getattr(getattr(request, "state", None), "user_id", None):
            session.info["user_id"] = request.state.user_id
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, base_url="http://testserver")
        signup_res = client.post(
            "/api/v1/auth/signup",
            json={
                "full_name": "Date Filter User",
                "client_id": "DF1001",
                "email": "df@example.com",
                "password": "Strong-Password-123!",
            },
        )
        assert signup_res.status_code == 201
        login_res = client.post(
            "/api/v1/auth/login",
            json={"client_id": "DF1001", "password": "Strong-Password-123!"},
        )
        assert login_res.status_code == 200
        user_id = login_res.json()["user"]["id"]

        with factory() as session:
            session.info["user_id"] = user_id
            # 2026-12-06 18:29:59 UTC == 2026-12-06 23:59:59 IST (belongs to 2026-12-06)
            # 2026-12-06 18:30:00 UTC == 2026-12-07 00:00:00 IST (belongs to 2026-12-07)
            session.add_all([
                PaperOrderRecord(
                    order_id="ord-dec06",
                    user_id=user_id,
                    client_order_id="cid-dec06",
                    instrument_identifier="NIFTY08DEC2625850CE",
                    side="BUY",
                    requested_quantity=65,
                    filled_quantity=65,
                    average_fill_price=Decimal("125.00"),
                    reference_price=Decimal("125.00"),
                    status="FILLED",
                    created_at=datetime(2026, 12, 6, 18, 29, 59, tzinfo=timezone.utc),
                ),
                PaperOrderRecord(
                    order_id="ord-dec07",
                    user_id=user_id,
                    client_order_id="cid-dec07",
                    instrument_identifier="NIFTY08DEC2625900CE",
                    side="BUY",
                    requested_quantity=65,
                    filled_quantity=65,
                    average_fill_price=Decimal("130.00"),
                    reference_price=Decimal("130.00"),
                    status="FILLED",
                    created_at=datetime(2026, 12, 6, 18, 30, 0, tzinfo=timezone.utc),
                ),
            ])
            session.commit()

        dec06 = client.get("/api/v1/paper/orders?order_date=2026-12-06")
        assert dec06.status_code == 200
        assert [row["order_id"] for row in dec06.json()] == ["ord-dec06"]

        dec07 = client.get("/api/v1/paper/orders?order_date=2026-12-07")
        assert dec07.status_code == 200
        assert [row["order_id"] for row in dec07.json()] == ["ord-dec07"]

        empty_day = client.get("/api/v1/paper/orders?order_date=2026-12-05")
        assert empty_day.status_code == 200
        assert empty_day.json() == []
    finally:
        app.dependency_overrides.pop(get_db, None)
        sqlite_engine.dispose()


def test_list_trades_filters_by_ist_trade_date(monkeypatch) -> None:
    from datetime import datetime, timezone
    from decimal import Decimal
    from fastapi import Request
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.auth import routes as auth_routes
    from app.db import get_db
    from app.execution.models import PaperOrderRecord, PaperPositionRecord, PaperTradeRecord

    monkeypatch.setattr(auth_routes.settings, "auth_cookie_secure", False)
    sqlite_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(sqlite_engine)
    factory = sessionmaker(bind=sqlite_engine, autoflush=False)

    def _override_db(request: Request = None):
        session = factory()
        if request is not None and getattr(getattr(request, "state", None), "user_id", None):
            session.info["user_id"] = request.state.user_id
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app, base_url="http://testserver")
        signup_res = client.post(
            "/api/v1/auth/signup",
            json={
                "full_name": "Margin Filter User",
                "client_id": "MF1001",
                "email": "mf@example.com",
                "password": "Strong-Password-123!",
            },
        )
        assert signup_res.status_code == 201
        login_res = client.post(
            "/api/v1/auth/login",
            json={"client_id": "MF1001", "password": "Strong-Password-123!"},
        )
        assert login_res.status_code == 200
        user_id = login_res.json()["user"]["id"]

        with factory() as session:
            session.info["user_id"] = user_id
            ord1 = PaperOrderRecord(
                order_id="mf-ord-06",
                user_id=user_id,
                client_order_id="mf-cid-06",
                instrument_identifier="NIFTY08DEC2625850CE",
                side="BUY",
                requested_quantity=65,
                filled_quantity=65,
                average_fill_price=Decimal("125.00"),
                reference_price=Decimal("125.00"),
                status="FILLED",
            )
            ord2 = PaperOrderRecord(
                order_id="mf-ord-07",
                user_id=user_id,
                client_order_id="mf-cid-07",
                instrument_identifier="NIFTY08DEC2625900CE",
                side="BUY",
                requested_quantity=65,
                filled_quantity=65,
                average_fill_price=Decimal("130.00"),
                reference_price=Decimal("130.00"),
                status="FILLED",
            )
            session.add_all([ord1, ord2])
            session.flush()
            pos1 = PaperPositionRecord(
                user_id=user_id,
                instrument_identifier="NIFTY08DEC2625850CE",
                opening_order_id=ord1.order_id,
                quantity=65,
                average_entry_price=Decimal("125.00"),
                stop_loss_price=Decimal("110.00"),
                target_price=Decimal("150.00"),
                status="CLOSED",
            )
            pos2 = PaperPositionRecord(
                user_id=user_id,
                instrument_identifier="NIFTY08DEC2625900CE",
                opening_order_id=ord2.order_id,
                quantity=65,
                average_entry_price=Decimal("130.00"),
                stop_loss_price=Decimal("115.00"),
                target_price=Decimal("160.00"),
                status="OPEN",
            )
            session.add_all([pos1, pos2])
            session.flush()
            session.add_all([
                PaperTradeRecord(
                    user_id=user_id,
                    position_id=pos1.id,
                    instrument_identifier="NIFTY08DEC2625850CE",
                    entry_quantity=65,
                    exit_quantity=65,
                    average_entry_price=Decimal("125.00"),
                    average_exit_price=Decimal("140.00"),
                    gross_realized_pnl=Decimal("975.00"),
                    transaction_costs=Decimal("48.00"),
                    net_realized_pnl=Decimal("927.00"),
                    status="CLOSED",
                    opened_at=datetime(2026, 12, 6, 18, 29, 59, tzinfo=timezone.utc),
                    closed_at=datetime(2026, 12, 6, 18, 29, 59, tzinfo=timezone.utc),
                ),
                PaperTradeRecord(
                    user_id=user_id,
                    position_id=pos2.id,
                    instrument_identifier="NIFTY08DEC2625900CE",
                    entry_quantity=65,
                    exit_quantity=0,
                    average_entry_price=Decimal("130.00"),
                    status="OPEN",
                    opened_at=datetime(2026, 12, 6, 18, 30, 0, tzinfo=timezone.utc),
                ),
            ])
            session.commit()

        dec06 = client.get("/api/v1/paper/trades?trade_date=2026-12-06")
        assert dec06.status_code == 200
        assert [row["instrument_identifier"] for row in dec06.json()] == ["NIFTY08DEC2625850CE"]

        dec07 = client.get("/api/v1/paper/trades?trade_date=2026-12-07")
        assert dec07.status_code == 200
        assert [row["instrument_identifier"] for row in dec07.json()] == ["NIFTY08DEC2625900CE"]

        empty_day = client.get("/api/v1/paper/trades?trade_date=2026-12-05")
        assert empty_day.status_code == 200
        assert empty_day.json() == []
    finally:
        app.dependency_overrides.pop(get_db, None)
        sqlite_engine.dispose()
