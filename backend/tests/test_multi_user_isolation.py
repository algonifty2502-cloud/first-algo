from decimal import Decimal
import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import routes as auth_routes
from app.broker import routes as broker_routes
from app.broker.base import BrokerType
from app.broker.registry import get_user_broker_registry, clear_user_broker_registry
from app.db import Base, get_db
from app.execution import routes as execution_routes
from app.execution.models import PaperOrderRecord, PaperPositionRecord
from app.portfolio import routes as portfolio_routes
from app.risk import routes as risk_routes
from app.strategy import routes as strategy_routes
from app.strategy.user_strategy_registry import (
    get_user_strategy_engine,
    clear_user_strategy_engine,
)
from app.audit import routes as audit_routes
from app.audit.service import record_event
from app.market_data.angel_one_feed import angel_one_feed


def create_test_app(monkeypatch):
    monkeypatch.setattr(auth_routes.settings, "auth_jwt_secret", "isolation-test-jwt-secret-32-chars-long!")
    monkeypatch.setattr(auth_routes.settings, "auth_cookie_secure", False)

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    import app.broker.models  # ensure models registered
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr("app.db.SessionLocal", factory)
    monkeypatch.setattr("app.strategy.user_strategy_registry.app_db.SessionLocal", factory)

    def override_db(request: Request = None):
        session = factory()
        if request is not None and getattr(getattr(request, "state", None), "user_id", None):
            session.info["user_id"] = request.state.user_id
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(auth_routes.router)
    for protected_router in (
        execution_routes.router,
        portfolio_routes.router,
        risk_routes.router,
        strategy_routes.router,
        broker_routes.router,
        audit_routes.router,
    ):
        app.include_router(protected_router, dependencies=[Depends(auth_routes.require_authenticated_user)])

    app.dependency_overrides[get_db] = override_db
    return app, factory, engine


def setup_user(client: TestClient, name: str, client_id: str, email: str, password: str = "Strong-Password-123!"):
    resp = client.post("/api/v1/auth/signup", json={
        "full_name": name,
        "client_id": client_id,
        "email": email,
        "password": password,
    })
    assert resp.status_code == 201

    login = client.post("/api/v1/auth/login", json={
        "client_id": client_id,
        "password": password,
    })
    assert login.status_code == 200
    user_data = login.json()["user"]
    csrf = client.cookies.get("nifty_csrf", "")
    return user_data, {"X-CSRF-Token": csrf}


def test_user_orders_and_positions_are_strictly_isolated(monkeypatch):
    """User X cannot view, access, or cancel User Y's orders or positions."""
    app, factory, engine = create_test_app(monkeypatch)
    client_a = TestClient(app, base_url="http://testserver")
    client_b = TestClient(app, base_url="http://testserver")

    user_a, csrf_a = setup_user(client_a, "User Alice", "ALICE01", "alice@example.com")
    user_b, csrf_b = setup_user(client_b, "User Bob", "BOB02", "bob@example.com")

    order_id = "PAPER-ORD-ALICE001"
    # Seed a PENDING paper order and an OPEN position for User A
    with factory() as session:
        session.info["user_id"] = user_a["id"]
        order = PaperOrderRecord(
            order_id=order_id,
            client_order_id="ALICE-ORD-001",
            instrument_identifier="SIM:NIFTY:20261203:25850:CE",
            side="BUY",
            requested_quantity=65,
            reference_price=Decimal("152.00"),
            order_type="LIMIT",
            status="PENDING",
        )
        pos = PaperPositionRecord(
            instrument_identifier="SIM:NIFTY:20261203:25850:CE",
            opening_order_id=order_id,
            quantity=65,
            average_entry_price=Decimal("152.00"),
            stop_loss_price=Decimal("140.00"),
            target_price=Decimal("170.00"),
            status="OPEN",
        )
        session.add(order)
        session.add(pos)
        session.commit()

    # User A sees 1 order
    list_a = client_a.get("/api/v1/paper/orders")
    assert list_a.status_code == 200
    assert len(list_a.json()) == 1
    assert list_a.json()[0]["order_id"] == order_id

    # User B lists orders -> MUST BE EMPTY
    list_b = client_b.get("/api/v1/paper/orders")
    assert list_b.status_code == 200
    assert len(list_b.json()) == 0

    # User B attempts to access User A's order by ID -> MUST RETURN 404
    get_b = client_b.get(f"/api/v1/paper/orders/{order_id}")
    assert get_b.status_code == 404

    # User B attempts to cancel User A's order -> MUST RETURN 404
    cancel_b = client_b.post(f"/api/v1/paper/orders/{order_id}/cancel", headers=csrf_b)
    assert cancel_b.status_code == 404

    # User A cancels their own order -> SUCCESS
    cancel_a = client_a.post(f"/api/v1/paper/orders/{order_id}/cancel", headers=csrf_a)
    assert cancel_a.status_code == 200
    assert cancel_a.json()["status"] == "CANCELLED"

    # User A sees their current open position
    pos_a = client_a.get("/api/v1/paper/positions/current")
    assert pos_a.status_code == 200
    assert pos_a.json()["instrument_identifier"] == "SIM:NIFTY:20261203:25850:CE"

    # User B sees NO open position (404)
    pos_b = client_b.get("/api/v1/paper/positions/current")
    assert pos_b.status_code == 404


def test_user_paper_trading_capital_and_portfolio_are_isolated(monkeypatch):
    """Changes in User X's capital, margin, or P&L never leak into User Y."""
    app, factory, engine = create_test_app(monkeypatch)
    client_a = TestClient(app, base_url="http://testserver")
    client_b = TestClient(app, base_url="http://testserver")

    setup_user(client_a, "Trader One", "TRADER01", "t1@example.com")
    setup_user(client_b, "Trader Two", "TRADER02", "t2@example.com")
    csrf_a = {"X-CSRF-Token": client_a.cookies.get("nifty_csrf", "")}
    csrf_b = {"X-CSRF-Token": client_b.cookies.get("nifty_csrf", "")}

    # User A resets virtual capital to ₹5,00,000
    reset_a = client_a.post("/api/v1/portfolio/reset-virtual-capital", json={"confirm": True, "starting_capital": "500000.00"}, headers=csrf_a)
    assert reset_a.status_code == 200
    summary_a = reset_a.json()
    assert summary_a["total_capital"] == "500000.00"

    # User B checks portfolio summary -> default capital unchanged (not 500000)
    summary_b = client_b.get("/api/v1/portfolio/summary").json()
    assert summary_b.get("total_capital") != "500000.00"

    # User B resets virtual capital to ₹2,00,000
    reset_b = client_b.post("/api/v1/portfolio/reset-virtual-capital", json={"confirm": True, "starting_capital": "200000.00"}, headers=csrf_b)
    assert reset_b.status_code == 200
    assert reset_b.json()["total_capital"] == "200000.00"

    # Verify User A's capital remains ₹5,00,000
    summary_a_after = client_a.get("/api/v1/portfolio/summary").json()
    assert summary_a_after["total_capital"] == "500000.00"


def test_user_risk_settings_are_isolated(monkeypatch):
    """User X's risk parameters (max loss, square-off, emergency stop) never affect User Y."""
    app, factory, engine = create_test_app(monkeypatch)
    client_a = TestClient(app, base_url="http://testserver")
    client_b = TestClient(app, base_url="http://testserver")

    setup_user(client_a, "Risk User A", "RISKA01", "riska@example.com")
    setup_user(client_b, "Risk User B", "RISKB02", "riskb@example.com")
    csrf_a = {"X-CSRF-Token": client_a.cookies.get("nifty_csrf", "")}
    csrf_b = {"X-CSRF-Token": client_b.cookies.get("nifty_csrf", "")}

    # User A updates risk settings
    update_a = client_a.put("/api/v1/risk/settings", json={
        "daily_max_loss": "12500.00",
        "stop_loss_pct": "15.00",
        "profit_target_pct": "35.00",
    }, headers=csrf_a)
    assert update_a.status_code == 200
    risk_a = update_a.json()
    assert risk_a["daily_max_loss"] == "12500.00"

    # User B reads risk settings -> MUST NOT see User A's values
    risk_b = client_b.get("/api/v1/risk/settings").json()
    assert risk_b.get("daily_max_loss") != "12500.00"

    # User A toggles Emergency Stop
    client_a.put("/api/v1/risk/emergency-stop", json={"active": True}, headers=csrf_a)
    assert client_a.get("/api/v1/risk/settings").json()["emergency_stop"] is True

    # User B's emergency stop remains False
    assert client_b.get("/api/v1/risk/settings").json()["emergency_stop"] is False


def test_user_multi_broker_configurations_are_isolated(monkeypatch):
    """User X connecting Angel One or switching to LIVE mode never exposes credentials or alters User Y."""
    app, factory, engine = create_test_app(monkeypatch)
    client_a = TestClient(app, base_url="http://testserver")
    client_b = TestClient(app, base_url="http://testserver")

    user_a, csrf_a = setup_user(client_a, "Broker User A", "BROKER01", "broker1@example.com")
    user_b, csrf_b = setup_user(client_b, "Broker User B", "BROKER02", "broker2@example.com")

    # User A connects Angel One broker in sandbox mode (no password provided -> simulated sandbox auth)
    conn_a = client_a.post("/api/v1/brokers/ANGEL_ONE/connect", json={
        "api_key": "ao_sandbox_key",
        "client_code": "ALICE_AO",
    }, headers=csrf_a)
    assert conn_a.status_code == 200

    # User A's summary shows Angel One connected
    summary_a = client_a.get("/api/v1/brokers/summary").json()
    ao_a = next(b for b in summary_a["brokers"] if b["broker"] == "ANGEL_ONE")
    assert ao_a["connected"] is True
    assert "AL" in (ao_a["account_id_masked"] or "")

    # User B's summary MUST show Angel One as DISCONNECTED
    summary_b = client_b.get("/api/v1/brokers/summary").json()
    ao_b = next(b for b in summary_b["brokers"] if b["broker"] == "ANGEL_ONE")
    assert ao_b["connected"] is False
    assert ao_b["account_id_masked"] is None

    # User A selects ZERODHA as active route
    set_route_a = client_a.put("/api/v1/brokers/active", json={"broker": "ZERODHA"}, headers=csrf_a)
    assert set_route_a.status_code == 200

    # User B's active route remains default (ANGEL_ONE)
    assert client_b.get("/api/v1/brokers/summary").json()["selected_broker"] == "ANGEL_ONE"


def test_user_strategy_automation_and_engine_are_isolated(monkeypatch):
    """Starting or stopping User X's algo never starts or stops User Y's algo."""
    monkeypatch.setattr(angel_one_feed, "connected", True)
    app, factory, engine = create_test_app(monkeypatch)
    client_a = TestClient(app, base_url="http://testserver")
    client_b = TestClient(app, base_url="http://testserver")

    user_a, csrf_a = setup_user(client_a, "Algo User A", "ALGO01", "algo1@example.com")
    user_b, csrf_b = setup_user(client_b, "Algo User B", "ALGO02", "algo2@example.com")

    with factory() as session:
        session.info["user_id"] = user_a["id"]
        reg_a = get_user_strategy_engine(user_a["id"], db=session)
        session.info["user_id"] = user_b["id"]
        reg_b = get_user_strategy_engine(user_b["id"], db=session)

    # Initial state: both stopped
    reg_a.setup.data_feed_valid = False
    reg_b.setup.data_feed_valid = False

    # Keep this isolation test independent of the wall-clock square-off cutoff
    monkeypatch.setattr("app.risk.square_off.intraday_square_off_window_closed", lambda db, now=None: False)

    # User A starts automation
    start_a = client_a.post("/api/v1/strategy/automation/start", headers=csrf_a)
    assert start_a.status_code == 200
    assert reg_a.setup.data_feed_valid is True

    # User B's automation MUST REMAIN STOPPED
    assert reg_b.setup.data_feed_valid is False
    status_b = client_b.get("/api/v1/strategy/automation/status").json()
    assert status_b["automation"] in ("stopped", "ready")

    # User A stops automation
    stop_a = client_a.post("/api/v1/strategy/automation/stop", headers=csrf_a)
    assert stop_a.status_code == 200
    assert reg_a.setup.data_feed_valid is False

    # Clean up
    clear_user_strategy_engine(user_a["id"])
    clear_user_strategy_engine(user_b["id"])
    clear_user_broker_registry(user_a["id"])
    clear_user_broker_registry(user_b["id"])


def test_system_logs_are_tenant_scoped(monkeypatch):
    """User X's system audit events are never visible to User Y."""
    app, factory, engine = create_test_app(monkeypatch)
    client_a = TestClient(app, base_url="http://testserver")
    client_b = TestClient(app, base_url="http://testserver")

    user_a, _ = setup_user(client_a, "Log User A", "LOGA01", "loga@example.com")
    user_b, _ = setup_user(client_b, "Log User B", "LOGB02", "logb@example.com")

    # Record event for User A via DB session
    with factory() as session:
        session.info["user_id"] = user_a["id"]
        record_event(session, category="security", event="user_a_action", message="Alice executed confidential action")
        session.commit()

    # User A reads logs -> sees Alice's event
    logs_a = client_a.get("/api/v1/system/logs").json()
    assert any(log["event"] == "user_a_action" for log in logs_a)

    # User B reads logs -> MUST NOT see Alice's event
    logs_b = client_b.get("/api/v1/system/logs").json()
    assert not any(log["event"] == "user_a_action" for log in logs_b)
