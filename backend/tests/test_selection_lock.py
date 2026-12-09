"""A running algo keeps its CE/PE strikes + lots against background polls, but follows explicit user edits."""
from fastapi.testclient import TestClient

import app.strategy.user_strategy_registry as usr
from app.strategy.algo_state import read_algo_start_params, set_algo_running
from tests.test_multi_user_isolation import create_test_app, setup_user


def _client_with_bind_spy(monkeypatch):
    from fastapi import Depends

    import app.auth.routes as auth_routes
    from app.market_data import routes as market_data_routes

    app, factory, _engine = create_test_app(monkeypatch)
    app.include_router(market_data_routes.router, dependencies=[Depends(auth_routes.require_authenticated_user)])
    client = TestClient(app, base_url="http://testserver")
    user, _csrf = setup_user(client, "Lock User", "LOCK01", "lock01@example.com")
    calls: list[dict] = []
    monkeypatch.setattr(usr, "bind_user_dual_contracts", lambda **kw: calls.append(kw) or {})
    return client, factory, user["id"], calls


def _poll(client, **extra):
    return client.get(
        "/api/v1/market-data/angel-one/feed-status",
        params={"ce_strike": 25600, "pe_strike": 25600, "expiry": "2099-01-29", "ce_lots": 1, "pe_lots": 1, **extra},
    )


def test_feed_status_does_not_rebind_running_algo(monkeypatch):
    client, factory, uid, calls = _client_with_bind_spy(monkeypatch)
    with factory() as s:
        s.info["user_id"] = uid
        set_algo_running(uid, True, s, ce_strike=25900, pe_strike=25900, ce_lots=2, pe_lots=3)
    assert _poll(client).status_code == 200
    assert calls == []


def test_feed_status_rebinds_when_algo_not_running(monkeypatch):
    client, _factory, _uid, calls = _client_with_bind_spy(monkeypatch)
    assert _poll(client).status_code == 200
    assert len(calls) == 1 and calls[0]["ce_strike"] == 25600


def test_explicit_edit_rebinds_running_algo_and_saves_it(monkeypatch):
    client, factory, uid, calls = _client_with_bind_spy(monkeypatch)
    with factory() as s:
        s.info["user_id"] = uid
        set_algo_running(uid, True, s, ce_strike=25900, pe_strike=25900, ce_lots=2, pe_lots=3)
    assert _poll(client, apply_selection="true").status_code == 200
    assert len(calls) == 1 and calls[0]["ce_strike"] == 25600 and calls[0]["pe_lots"] == 1
    with factory() as s:
        s.info["user_id"] = uid
        saved = read_algo_start_params(uid, s)
    assert saved["ce_strike"] == 25600 and saved["pe_strike"] == 25600
    assert saved["ce_lots"] == 1 and saved["pe_lots"] == 1
