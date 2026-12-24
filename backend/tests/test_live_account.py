"""LIVE mode reads the connected Angel One demat account, never the paper ledger."""
from decimal import Decimal

import pytest

from app.broker.base import BrokerType
from app.live_account import service as live


class FakeAngelAdapter:
    _connected = True
    _jwt_token = "jwt"

    def __init__(self):
        self.calls = 0

    def fetch_rms(self):
        self.calls += 1
        return {"status": True, "data": {
            "net": "180500.50", "availablecash": "180500.50", "utiliseddebits": "69499.50",
            "availableintradaypayin": "0", "availablelimitmargin": "0", "collateral": "0",
            "utilisedspan": "0", "utilisedoptionpremium": "69499.50", "m2mrealized": "1200", "m2munrealized": "-300",
        }}

    def fetch_positions(self):
        self.calls += 1
        return {"status": True, "data": [
            # open long CE
            {"tradingsymbol": "NIFTY08DEC2625950CE", "symboltoken": "1", "producttype": "INTRADAY", "exchange": "NFO",
             "netqty": "65", "buyqty": "65", "sellqty": "0", "buyavgprice": "30.00", "sellavgprice": "0",
             "netprice": "30.00", "ltp": "25.40", "realised": "0", "unrealised": "-299.00", "pnl": "-299.00"},
            # closed PE round trip, profit
            {"tradingsymbol": "NIFTY08DEC2625600PE", "symboltoken": "2", "producttype": "INTRADAY", "exchange": "NFO",
             "netqty": "0", "buyqty": "65", "sellqty": "65", "buyavgprice": "20.00", "sellavgprice": "38.50",
             "netprice": "0", "ltp": "37.00", "realised": "1202.50", "unrealised": "0", "pnl": "1202.50"},
        ]}

    def fetch_order_book(self):
        self.calls += 1
        return {"status": True, "data": [
            {"orderid": "A1", "tradingsymbol": "NIFTY08DEC2625600PE", "transactiontype": "BUY", "quantity": "65",
             "filledshares": "65", "averageprice": "20.00", "price": "0", "status": "complete", "ordertype": "MARKET",
             "updatetime": "08-Dec-2026 09:20:11", "producttype": "INTRADAY", "exchange": "NFO"},
            {"orderid": "A2", "tradingsymbol": "NIFTY08DEC2625600PE", "transactiontype": "SELL", "quantity": "65",
             "filledshares": "65", "averageprice": "38.50", "price": "0", "status": "complete", "ordertype": "MARKET",
             "updatetime": "08-Dec-2026 10:05:00", "producttype": "INTRADAY", "exchange": "NFO"},
            {"orderid": "A3", "tradingsymbol": "NIFTY08DEC2625950CE", "transactiontype": "BUY", "quantity": "65",
             "filledshares": "0", "averageprice": "0", "price": "29", "status": "rejected", "text": "Insufficient funds",
             "ordertype": "LIMIT", "updatetime": "08-Dec-2026 11:00:00"},
        ]}


class FakeRegistry:
    def __init__(self, adapter, selected=BrokerType.ANGEL_ONE):
        self.adapter = adapter
        self.selected = selected

    def get_selected_broker(self):
        return self.selected

    def get_adapter(self, broker_type):
        return self.adapter


@pytest.fixture
def fake_broker(monkeypatch):
    adapter = FakeAngelAdapter()
    reg = FakeRegistry(adapter)
    monkeypatch.setattr("app.broker.registry.get_user_broker_registry", lambda user_id=None, db=None: reg)
    monkeypatch.setattr(live, "today_ist", lambda: "2026-12-08")
    live.clear_live_account_cache()
    yield adapter, reg
    live.clear_live_account_cache()


def test_live_summary_uses_real_broker_funds_positions_and_pnl(fake_broker):
    s = live.live_portfolio_summary("u1")
    assert s["source"] == "BROKER"
    assert s["available_capital"] == "180500.50"
    assert s["used_capital"] == "69499.50"
    assert s["total_capital"] == "250000.00"
    assert s["daily_gross_pnl"] == "903.50"
    assert Decimal(s["daily_pnl"]) == Decimal("903.50") - Decimal(s["total_charges"]) and Decimal(s["total_charges"]) > 0
    assert [p["instrument_identifier"] for p in s["open_positions"]] == ["NIFTY08DEC2625950CE"]
    pos = s["open_positions"][0]
    assert pos["quantity"] == 65 and pos["average_entry_price"] == "30.00" and pos["ltp"] == "25.40"
    assert pos["stop_loss_price"] is None
    assert s["winning_trades"] == 1 and s["losing_trades"] == 0 and s["win_rate_pct"] == "100.00"


def test_live_orders_map_broker_order_book(fake_broker):
    rows = live.live_orders("u1")
    by_id = {r["order_id"]: r for r in rows}
    assert by_id["A2"]["status"] == "FILLED" and by_id["A2"]["average_fill_price"] == "38.50"
    assert by_id["A3"]["status"] == "REJECTED" and by_id["A3"]["rejection_reason"] == "Insufficient funds"
    assert rows[0]["order_id"] == "A3"  # newest first
    assert by_id["A1"]["created_at"].startswith("2026-12-08T03:50:11")  # 09:20:11 IST -> UTC
    # Broker order book only has today's orders
    assert live.live_orders("u1", order_date="2026-12-07") == []


def test_live_trades_are_closed_broker_round_trips(fake_broker):
    trades = live.live_trades("u1")
    assert len(trades) == 1
    t = trades[0]
    assert t["instrument_identifier"] == "NIFTY08DEC2625600PE"
    assert t["average_entry_price"] == "20.00" and t["average_exit_price"] == "38.50"
    assert t["gross_realized_pnl"] == "1202.50"
    assert Decimal(t["transaction_costs"]) > 47  # two orders of ₹20 + GST, plus STT and exchange charges
    assert Decimal(t["net_realized_pnl"]) == Decimal("1202.50") - Decimal(t["transaction_costs"])


def test_live_data_is_cached_briefly_to_respect_broker_rate_limits(fake_broker):
    adapter, _ = fake_broker
    live.live_portfolio_summary("u1")
    first = adapter.calls
    live.live_portfolio_summary("u1")
    live.live_orders("u1")
    assert adapter.calls == first


def test_live_data_requires_connected_angel_one(fake_broker):
    adapter, reg = fake_broker
    adapter._connected = False
    with pytest.raises(live.LiveAccountError, match="not connected"):
        live.live_portfolio_summary("u1")
    adapter._connected = True
    reg.selected = BrokerType.ZERODHA
    with pytest.raises(live.LiveAccountError, match="Angel One only"):
        live.live_orders("u1")


def test_live_routes_return_409_instead_of_paper_data(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.db import get_db
    from app.live_account.routes import router

    class Disconnected(FakeAngelAdapter):
        _connected = False

    monkeypatch.setattr("app.broker.registry.get_user_broker_registry",
                        lambda user_id=None, db=None: FakeRegistry(Disconnected()))
    app = FastAPI()
    app.include_router(router)

    class _S:
        info = {"user_id": "u1"}

    app.dependency_overrides[get_db] = lambda: _S()
    client = TestClient(app)
    for path in ("/api/v1/live/portfolio/summary", "/api/v1/live/orders", "/api/v1/live/trades"):
        r = client.get(path)
        assert r.status_code == 409, path
        assert "not connected" in r.json()["detail"]


def _http_403():
    import io
    import urllib.error

    return urllib.error.HTTPError("https://apiconnect.angelone.in/x", 403, "Forbidden", {},
                                  io.BytesIO(b'{"message":"Access denied because of exceeding access rate"}'))


@pytest.fixture
def fast_limits(monkeypatch):
    monkeypatch.setattr(live, "_MIN_CALL_GAP_SECONDS", 0.05)
    monkeypatch.setattr(live, "_RATE_LIMIT_RETRY_DELAY", 0.05)


def test_concurrent_dashboard_requests_share_one_broker_call(fake_broker, fast_limits):
    import threading

    adapter, _ = fake_broker
    calls = {"n": 0}
    original = adapter.fetch_positions

    def slow_positions():
        calls["n"] += 1
        import time as _t
        _t.sleep(0.2)
        return original()

    adapter.fetch_positions = slow_positions
    errors = []

    def worker():
        try:
            live.live_trades("u1")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert calls["n"] == 1


def test_rate_limit_403_is_retried_once(fake_broker, fast_limits):
    adapter, _ = fake_broker
    original = adapter.fetch_positions
    state = {"n": 0}

    def flaky():
        state["n"] += 1
        if state["n"] == 1:
            raise _http_403()
        return original()

    adapter.fetch_positions = flaky
    assert len(live.live_trades("u1")) == 1
    assert state["n"] == 2


def test_broker_refusal_serves_last_real_data_then_reports_error(fake_broker, fast_limits, monkeypatch):
    adapter, _ = fake_broker
    first = live.live_portfolio_summary("u1")
    monkeypatch.setattr(live, "_CACHE_TTL_SECONDS", 0.0)

    def always_403():
        raise _http_403()

    adapter.fetch_positions = always_403
    again = live.live_portfolio_summary("u1")  # stale-but-real data, not an error
    assert again["daily_pnl"] == first["daily_pnl"]

    monkeypatch.setattr(live, "_STALE_OK_SECONDS", 0.0)
    with pytest.raises(live.LiveAccountError, match="exceeding access rate"):
        live.live_portfolio_summary("u1")


def test_live_summary_empty_rms_is_unavailable_not_paper(fake_broker, monkeypatch):
    adapter, _ = fake_broker
    monkeypatch.setattr(adapter, "fetch_rms", lambda: {"status": True, "message": "SUCCESS", "data": None})
    s = live.live_portfolio_summary("u1")
    assert s["funds_status"] == "UNAVAILABLE"
    assert s["available_capital"] is None and s["total_capital"] is None and s["used_capital"] is None
    assert s["funds_message"]


def test_live_summary_serves_last_known_funds_when_rms_goes_empty(fake_broker, monkeypatch):
    adapter, _ = fake_broker
    first = live.live_portfolio_summary("u1")
    assert first["funds_status"] == "LIVE"
    monkeypatch.setattr(adapter, "fetch_rms", lambda: {"status": True, "data": None})
    live._CACHE.pop(("u1", live._RMS_KEY), None)
    s = live.live_portfolio_summary("u1")
    assert s["funds_status"] == "STALE"
    assert s["available_capital"] == "180500.50"
    assert "last known" in s["funds_message"]


def test_gateway_invalid_token_reply_is_an_error_not_empty_data(fake_broker, monkeypatch):
    adapter, _ = fake_broker
    gateway = {"success": False, "message": "Invalid Token", "errorCode": "AG8001", "data": ""}
    monkeypatch.setattr(adapter, "fetch_positions", lambda: gateway)
    with pytest.raises(live.LiveAccountError, match="session expired"):
        live.live_portfolio_summary("u1")


def test_sandbox_session_is_rejected_for_live_data(fake_broker, monkeypatch):
    adapter, _ = fake_broker
    monkeypatch.setattr(adapter, "_jwt_token", "ao_sim_jwt_abc123", raising=False)
    with pytest.raises(live.LiveAccountError, match="SANDBOX"):
        live.live_portfolio_summary("u1")


def test_live_broker_card_shows_real_demat_funds(fake_broker):
    card = live.live_broker_card("u1")
    assert card["available_funds"] == "180500.50"
    assert card["used_margin"] == "69499.50"
    assert card["positions_count"] == 1 and card["orders_count"] == 3


def test_broker_summary_replaces_placeholder_funds_in_live_mode(fake_broker):
    from types import SimpleNamespace

    from app.broker.routes import _summary

    class SummaryRegistry:
        def __init__(self, live_enabled):
            self.live_enabled = live_enabled

        def get_summary(self):
            return {"live_trading_enabled": self.live_enabled, "brokers": [
                {"broker": "ANGEL_ONE", "connected": True, "available_funds": "500000.00", "used_margin": "0.00",
                 "positions_count": 0, "orders_count": 0, "message": "CONNECTED"},
            ]}

    db = SimpleNamespace(info={"user_id": "u1"})
    live_card = _summary(SummaryRegistry(True), db)["brokers"][0]
    assert live_card["available_funds"] == "180500.50" and live_card["used_margin"] == "69499.50"
    assert live_card["positions_count"] == 1 and live_card["orders_count"] == 3
    paper_card = _summary(SummaryRegistry(False), db)["brokers"][0]
    assert paper_card["available_funds"] == "500000.00"


def test_broker_summary_never_shows_placeholder_when_live_funds_fail(fake_broker, monkeypatch):
    from types import SimpleNamespace

    from app.broker.routes import _summary

    adapter, _reg = fake_broker
    monkeypatch.setattr(adapter, "_jwt_token", "ao_sim_token", raising=False)

    class SummaryRegistry:
        def get_summary(self):
            return {"live_trading_enabled": True, "brokers": [
                {"broker": "ANGEL_ONE", "connected": True, "available_funds": "500000.00", "used_margin": "0.00",
                 "positions_count": 0, "orders_count": 0, "message": "CONNECTED"},
            ]}

    card = _summary(SummaryRegistry(), SimpleNamespace(info={"user_id": "u1"}))["brokers"][0]
    assert card["available_funds"] is None and card["used_margin"] is None
    assert card["message"].startswith("LIVE FUNDS UNAVAILABLE")
