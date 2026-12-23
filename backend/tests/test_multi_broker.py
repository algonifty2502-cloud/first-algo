import pytest
from decimal import Decimal

from app.broker.base import (
    BrokerOrderRequest,
    BrokerOrderModifyRequest,
    BrokerType,
    ExecutionMode,
    OrderProduct,
    OrderSide,
    OrderStatus,
    OrderType,
)
from app.broker.angel_one import AngelOneAdapter
from app.broker.zerodha import ZerodhaKiteAdapter
from app.broker.motilal_oswal import MotilalOswalAdapter
from app.broker.registry import MultiBrokerRegistry


def test_angel_one_adapter_lifecycle():
    adapter = AngelOneAdapter(sandbox=True)
    assert adapter.broker_type == BrokerType.ANGEL_ONE
    assert adapter.display_name == "Angel One SmartAPI"

    # Missing credentials fails
    fail_res = adapter.authenticate({"api_key": ""})
    assert not fail_res.success
    assert fail_res.error == "INVALID_CREDENTIALS"

    # Authenticate successfully in sandbox
    auth_res = adapter.authenticate({"api_key": "ao_test_key", "client_code": "A123456", "totp": "123456"})
    assert auth_res.success
    assert "A1***56" in (auth_res.account_id_masked or "")

    # Profile & Funds
    profile = adapter.get_profile()
    assert profile.client_id == "A123456"
    funds = adapter.get_funds()
    assert funds.available_cash > Decimal("0")

    # Place order
    req = BrokerOrderRequest(
        trading_symbol="NIFTY26NOV24000CE",
        side=OrderSide.BUY,
        quantity=25,
        price=Decimal("125.00"),
    )
    order_res = adapter.place_order(req, is_live=False)
    assert order_res.order_status == OrderStatus.FILLED
    assert order_res.filled_quantity == 25
    assert len(adapter.get_orders()) == 1
    assert len(adapter.get_positions()) == 1
    assert len(adapter.get_trade_book()) == 1

    # Modify & Cancel & Status
    mod_res = adapter.modify_order(order_res.order_id, BrokerOrderModifyRequest(order_id=order_res.order_id, quantity=50))
    assert mod_res.requested_quantity == 50
    st_res = adapter.get_order_status(order_res.order_id)
    assert st_res.order_id == order_res.order_id

    # Test connection
    conn_check = adapter.test_connection()
    assert conn_check["connected"] is True

    # Disconnect
    assert adapter.disconnect() is True
    assert adapter.test_connection()["connected"] is False


def test_zerodha_kite_adapter_lifecycle():
    adapter = ZerodhaKiteAdapter(sandbox=True)
    assert adapter.broker_type == BrokerType.ZERODHA
    assert adapter.display_name == "Zerodha Kite Connect"

    # Login URL generation
    login_url = adapter.get_login_url("my_api_key")
    assert "kite.zerodha.com/connect/login" in login_url
    assert "api_key=my_api_key" in login_url

    # Missing API Key fails
    fail_res = adapter.authenticate({"api_key": ""})
    assert not fail_res.success

    # Authenticate
    auth_res = adapter.authenticate({"api_key": "kite_key", "api_secret": "kite_sec", "user_id": "AB1234"})
    assert auth_res.success

    profile = adapter.get_profile()
    assert profile.client_id == "AB1234"
    funds = adapter.get_funds()
    assert funds.available_cash > Decimal("0")

    # Order execution
    req = BrokerOrderRequest(
        trading_symbol="NIFTY26NOV24000CE",
        side=OrderSide.BUY,
        quantity=50,
        price=Decimal("130.00"),
    )
    order_res = adapter.place_order(req, is_live=False)
    assert order_res.order_status == OrderStatus.FILLED
    assert len(adapter.get_positions()) == 1

    # Disconnect
    assert adapter.disconnect() is True


def test_motilal_oswal_adapter_lifecycle():
    adapter = MotilalOswalAdapter(sandbox=True)
    assert adapter.broker_type == BrokerType.MOTILAL_OSWAL
    assert adapter.display_name == "Motilal Oswal Open API"

    # Missing credentials
    fail_res = adapter.authenticate({"api_key": ""})
    assert not fail_res.success

    # Authenticate
    auth_res = adapter.authenticate({"api_key": "mo_key", "client_id": "MO8899", "totp": "654321"})
    assert auth_res.success

    profile = adapter.get_profile()
    assert profile.client_id == "MO8899"

    req = BrokerOrderRequest(
        trading_symbol="NIFTY26NOV24000CE",
        side=OrderSide.BUY,
        quantity=25,
        price=Decimal("126.00"),
    )
    order_res = adapter.place_order(req, is_live=False)
    assert order_res.order_status == OrderStatus.FILLED
    assert len(adapter.get_trade_book()) == 1


def test_multi_broker_registry_routing_and_safeguards():
    registry = MultiBrokerRegistry(sandbox=True)

    # All 3 brokers present in summary
    summary = registry.get_summary()
    assert len(summary["brokers"]) == 3
    assert summary["execution_mode"] == "PAPER"
    assert summary["live_trading_enabled"] is False

    # Connect Angel One and Zerodha
    registry.get_adapter(BrokerType.ANGEL_ONE).authenticate({"api_key": "k", "client_code": "AO_CLIENT"})
    registry.get_adapter(BrokerType.ZERODHA).authenticate({"api_key": "k", "user_id": "ZK_CLIENT"})

    # Set active execution broker to Zerodha
    registry.set_selected_broker(BrokerType.ZERODHA)
    assert registry.selected_broker == BrokerType.ZERODHA

    # Route order: Should route strictly to Zerodha (not Angel One or Motilal)
    req = BrokerOrderRequest(
        trading_symbol="NIFTY26NOV24000CE",
        side=OrderSide.BUY,
        quantity=25,
        price=Decimal("140.00"),
    )
    res = registry.route_strategy_order(req)
    assert res.broker == BrokerType.ZERODHA
    assert len(registry.get_adapter(BrokerType.ZERODHA).get_orders()) == 1
    assert len(registry.get_adapter(BrokerType.ANGEL_ONE).get_orders()) == 0

    # Single Open Position Protection:
    # Attempting another BUY should fail because a position is already open in Zerodha
    req_duplicate = BrokerOrderRequest(
        trading_symbol="NIFTY26NOV24000CE",
        side=OrderSide.BUY,
        quantity=25,
        price=Decimal("140.00"),
    )
    with pytest.raises(ValueError, match="One-open-position rule violated"):
        registry.route_strategy_order(req_duplicate)

    # Live trading requires explicit confirmation
    with pytest.raises(ValueError, match="confirmation flag required"):
        registry.enable_live_trading(confirmation=False)

    # Zerodha has no real order API here: LIVE is refused instead of faking orders
    with pytest.raises(ValueError, match="only available through Angel One"):
        registry.enable_live_trading(confirmation=True)
    registry.set_selected_broker(BrokerType.ANGEL_ONE)
    with pytest.raises(ValueError, match="PIN and TOTP"):  # sandbox login
        registry.enable_live_trading(confirmation=True)
    registry.get_adapter(BrokerType.ANGEL_ONE)._live_authenticated = True

    # Enable live trading with confirmation
    live_info = registry.enable_live_trading(confirmation=True)
    assert live_info["live_trading_enabled"] is True
    assert registry.execution_mode == ExecutionMode.LIVE

    # Disable live trading restores PAPER
    disable_info = registry.disable_live_trading()
    assert disable_info["live_trading_enabled"] is False
    assert registry.execution_mode == ExecutionMode.PAPER


def test_connected_brokers_persist_across_logout_restart_until_manual_disconnect(monkeypatch):
    from fastapi import Depends, FastAPI, Request
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.auth import routes as auth_routes
    from app.broker import registry as broker_registry
    from app.broker import routes as broker_routes
    from app.broker.models import BrokerAccountConfigRecord
    from app.db import Base, get_db

    monkeypatch.setattr(auth_routes.settings, "auth_jwt_secret", "persist-test-jwt-secret-32-chars-long!!")
    monkeypatch.setattr(auth_routes.settings, "auth_cookie_secure", False)

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr("app.db.SessionLocal", factory)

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
    app.include_router(broker_routes.router, dependencies=[Depends(auth_routes.require_authenticated_user)])
    app.dependency_overrides[get_db] = override_db

    client = TestClient(app, base_url="http://testserver")
    assert client.post("/api/v1/auth/signup", json={
        "full_name": "Persist User",
        "client_id": "PERSIST1",
        "email": "persist@example.com",
        "password": "Strong-Password-123!",
    }).status_code == 201
    login_res = client.post("/api/v1/auth/login", json={
        "client_id": "PERSIST1",
        "password": "Strong-Password-123!",
    })
    assert login_res.status_code == 200
    user_id = login_res.json()["user"]["id"]
    csrf = {"X-CSRF-Token": client.cookies.get("nifty_csrf", "")}

    # Connect Angel One and Zerodha, and route to Zerodha
    assert client.post("/api/v1/brokers/ANGEL_ONE/connect", json={
        "api_key": "ao_persist_key",
        "client_code": "AO9988",
    }, headers=csrf).status_code == 200
    assert client.post("/api/v1/brokers/ZERODHA/connect", json={
        "api_key": "zk_persist_key",
        "client_code": "ZK7766",
    }, headers=csrf).status_code == 200
    assert client.put("/api/v1/brokers/active", json={"broker": "ZERODHA"}, headers=csrf).status_code == 200

    # Logout MUST NOT disconnect connected brokers
    assert client.post("/api/v1/auth/logout", headers=csrf).status_code == 200

    # Simulate backend process restart (evict in-memory registry cache)
    broker_registry._user_broker_registries.pop(user_id, None)

    # Re-login (e.g. next day / months later) -> brokers restore automatically from encrypted DB state
    relogin = client.post("/api/v1/auth/login", json={
        "client_id": "PERSIST1",
        "password": "Strong-Password-123!",
    })
    assert relogin.status_code == 200
    csrf2 = {"X-CSRF-Token": client.cookies.get("nifty_csrf", "")}

    summary = client.get("/api/v1/brokers/summary").json()
    assert summary["selected_broker"] == "ZERODHA"
    by_broker = {b["broker"]: b for b in summary["brokers"]}
    assert by_broker["ANGEL_ONE"]["connected"] is True
    assert by_broker["ZERODHA"]["connected"] is True

    # Only manual disconnect clears connection & encrypted session
    assert client.post("/api/v1/brokers/ANGEL_ONE/disconnect", headers=csrf2).status_code == 200
    summary_after = client.get("/api/v1/brokers/summary").json()
    by_broker_after = {b["broker"]: b for b in summary_after["brokers"]}
    assert by_broker_after["ANGEL_ONE"]["connected"] is False
    assert by_broker_after["ZERODHA"]["connected"] is True

    with factory() as s:
        ao_row = s.scalar(select(BrokerAccountConfigRecord).where(
            BrokerAccountConfigRecord.user_id == user_id,
            BrokerAccountConfigRecord.broker == "ANGEL_ONE",
        ))
        zk_row = s.scalar(select(BrokerAccountConfigRecord).where(
            BrokerAccountConfigRecord.user_id == user_id,
            BrokerAccountConfigRecord.broker == "ZERODHA",
        ))
        assert ao_row is not None and ao_row.connected is False and ao_row.encrypted_session_json is None
        assert zk_row is not None and zk_row.connected is True and zk_row.encrypted_session_json is not None

    broker_registry.clear_user_broker_registry(user_id)
