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

    # Enable live trading with confirmation
    live_info = registry.enable_live_trading(confirmation=True)
    assert live_info["live_trading_enabled"] is True
    assert registry.execution_mode == ExecutionMode.LIVE

    # Disable live trading restores PAPER
    disable_info = registry.disable_live_trading()
    assert disable_info["live_trading_enabled"] is False
    assert registry.execution_mode == ExecutionMode.PAPER
