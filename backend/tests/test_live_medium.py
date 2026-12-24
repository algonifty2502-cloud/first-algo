"""LIVE mode: login expiry, connection checks, request limits, history, alerts and the Square Off button."""
from __future__ import annotations

import json
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.exc import OperationalError

from app import db as app_db
from app.broker import registry as reg_mod
from app.broker.angel_one import AngelOneAdapter, session_end
from app.broker.base import BrokerOrderRequest, BrokerType, OrderSide
from app.broker.registry import get_user_broker_registry
from app.execution import live_alerts, live_monitor, live_resting
from app.execution.live_state import real_exposure
from app.execution.paper_bridge import handle_strategy_signals
from app.market_data.angel_one_feed import angel_one_feed
from app.strategy import user_strategy_registry as usr
from app.strategy.three_candle_engine import CandleData, ThreeCandleState, ThreeCandleStrategyEngine
from tests.test_live_execution import SYMBOL, _build_setup_and_breakout, _confirmations_done, _tick, live_user  # noqa: F401
from tests.test_live_resting import _valid_setup
from tests.test_live_safety import (  # noqa: F401
    _fast, algo_position, live_client, market_sells, open_position, passes, sl_tick, wrap,
)

IST = ZoneInfo("Asia/Kolkata")


def _live_adapter(reply=None, error=None):
    a = AngelOneAdapter(sandbox=True)
    a._connected = a._live_authenticated = True
    a._jwt_token, a._feed_token, a._refresh_token, a._api_key, a._client_code = "J", "F", "R", "K", "TEST01"
    a.calls = []

    def req(path, payload=None, method="GET", timeout=10.0):
        a.calls.append(path)
        if error:
            raise error
        return reply or {"status": True, "data": {"name": "X"}}

    a._smartapi_request = req
    return a


# --------------------------------------------------------------- 1-2, 11. login


def test_login_ends_at_midnight_ist():
    at = datetime(2026, 12, 23, 9, 10, tzinfo=IST)
    assert session_end(at).astimezone(IST) == datetime(2026, 12, 24, 0, 0, tzinfo=IST)


def test_saved_login_of_an_older_version_shows_its_real_end():
    a = AngelOneAdapter(sandbox=True)
    login = datetime.now(timezone.utc) - timedelta(days=1)
    a.restore_session_state({"connected": True, "live_authenticated": True, "jwt_token": "J", "api_key": "K",
                             "token_expiry": (login + timedelta(days=3650)).isoformat()})
    assert a._token_expiry == session_end(login) and a.session_expired
    assert "EXPIRED" in a.get_status().message
    paper = AngelOneAdapter(sandbox=True)
    paper.authenticate({"api_key": "x", "client_code": "Y"})
    assert not paper.session_expired and "PAPER READY" in paper.get_status().message


def test_test_button_really_asks_angel_one():
    ok = _live_adapter()
    assert ok.test_connection()["status"] == "OK" and ok.calls[0].endswith("getProfile")
    assert ok.test_connection()["mode"] == "LIVE"
    dead = _live_adapter(reply={"success": False, "message": "Invalid Token", "errorCode": "AG8001"})
    res = dead.test_connection()
    assert res["status"] == "FAILED" and "connect it again" in res["message"]
    unreachable = _live_adapter(error=OSError("proxy refused the connection"))
    assert "cannot be reached" in unreachable.test_connection()["message"]
    busy = _live_adapter(error=urllib.error.HTTPError("u", 403, "rate", {}, None))
    assert busy.session_problem() is None  # rate limit is not an expired login


def _reply(self, body):
    class _R:
        __enter__ = lambda s: s
        __exit__ = lambda s, *a: False
        read = lambda s: json.dumps(body).encode()
    return _R()


def test_failed_reconnect_leaves_the_running_login_untouched(monkeypatch):
    a = _live_adapter()
    proxy = {"host": "10.0.0.1", "port": 8888}
    a.set_proxy(proxy)
    monkeypatch.setattr(AngelOneAdapter, "_open", lambda s, r, timeout: _reply(s, {"status": False, "message": "Invalid totp"}))
    res = a.authenticate({"api_key": "NEW", "client_code": "OTHER", "password": "1", "totp": "123456", "proxy": None})
    assert not res.success and a._connected
    assert (a._api_key, a._client_code, a._proxy) == ("K", "TEST01", proxy)


def test_refreshed_tokens_are_saved_and_reach_the_feed(live_user, monkeypatch):
    from app.broker.crypto import decrypt_broker_session
    from app.broker.models import BrokerAccountConfigRecord as Cfg

    uid, _eng, _fake = live_user
    a = AngelOneAdapter(sandbox=True)
    a._connected = a._live_authenticated = True
    a._jwt_token, a._feed_token, a._refresh_token, a._api_key, a._client_code = "J1", "F1", "R1", "K", "TEST01"
    a.on_session_refreshed = lambda: reg_mod._save_refreshed_session(uid, a)
    with app_db.SessionLocal() as s:
        s.add(Cfg(user_id=uid, broker="ANGEL_ONE", connected=True))
        s.commit()
    monkeypatch.setattr(AngelOneAdapter, "_open", lambda s, r, timeout: _reply(
        s, {"status": True, "data": {"jwtToken": "J2", "refreshToken": "R2", "feedToken": "F2"}}))
    angel_one_feed.configure("J1", "F1", "K", "TEST01")
    assert a._refresh_jwt_token()
    assert (angel_one_feed._jwt_token, angel_one_feed._feed_token) == ("J2", "F2")
    with app_db.SessionLocal() as s:
        row = s.query(Cfg).filter_by(user_id=uid).one()
        assert decrypt_broker_session(row.encrypted_session_json)["jwt_token"] == "J2"
    angel_one_feed.configure(None, None, None, None)


# --------------------------------------------------------------- 3, 6. request limit and speed


def test_order_book_and_positions_are_spaced_and_shared(monkeypatch):
    monkeypatch.setattr(AngelOneAdapter, "_READ_GAP_SECONDS", 0.2)
    a = _live_adapter(reply={"status": True, "data": []})
    started = time.monotonic()
    a.fetch_order_book()
    a.fetch_positions()  # another endpoint: no waiting
    assert time.monotonic() - started < 0.15
    a.recent_or_fetch("getOrderBook")  # the page reuses the reply
    assert len(a.calls) == 2
    a.fetch_order_book()
    assert 0.18 <= time.monotonic() - started < 0.6 and len(a.calls) == 3


def test_stop_loss_sell_goes_out_without_waiting_for_slow_reads(live_user, monkeypatch):
    uid, eng, fake = live_user
    ts = open_position(uid, eng, fake)
    sent = {}

    def hook(path, payload, real):
        if path.endswith(("/cancelOrder", "/getPosition")):
            time.sleep(0.4)
        if path.endswith("/placeOrder"):
            sent["at"] = time.monotonic()
        return real()

    wrap(fake, hook)
    started = time.monotonic()
    sl_tick(uid, eng, ts, "80", fake=fake)
    assert sent["at"] - started < 0.75  # both slow requests ran at the same time
    assert fake.net[SYMBOL] == 0


def test_market_sell_that_does_not_fill_is_cancelled_and_sent_again(live_user):
    uid, eng, fake = live_user
    ts = open_position(uid, eng, fake)
    stuck = {"on": True}

    def hook(path, payload, real):
        res = real()
        if path.endswith("/placeOrder") and payload["ordertype"] == "MARKET" and stuck["on"]:
            stuck["on"] = False  # price ran out of the protection band: the order stays open
            row = fake.orders[res["data"]["orderid"]]
            fake.net[SYMBOL] += int(row["quantity"])
            row.update(orderstatus="open", filledshares="0", averageprice=0, price="85.00")
        return res

    wrap(fake, hook)
    sl_tick(uid, eng, ts, "80", 30, fake)
    assert fake.orders["ORD3"]["orderstatus"] == "cancelled" and eng.setup.has_active_position
    sl_tick(uid, eng, ts, "78", 33, fake)
    assert fake.net[SYMBOL] == 0 and len(market_sells(fake)) == 2


# --------------------------------------------------------------- 7. history


def test_history_works_for_a_live_user_only():
    a = _live_adapter(reply={"status": True, "data": [["2026-12-23T09:15:00+05:30", 1, 2, 0.5, 1.5, 10]]})
    assert a.fetch_historical_candles(symbol_token="1") == [] and not a.calls  # PAPER: as before
    assert len(a.fetch_historical_candles(symbol_token="1", live=True)) == 1


@pytest.mark.parametrize("forming_high,state", [
    (None, ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT),
    (Decimal("105"), ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT),
    (Decimal("105.05"), ThreeCandleState.EXPIRED),  # broke out before the algo started: not traded late
])
def test_replayed_setup_ignores_a_breakout_that_already_happened(forming_high, state):
    eng = ThreeCandleStrategyEngine(SYMBOL)
    eng.setup.selected_contract_id = SYMBOL
    eng.setup.data_feed_valid = True
    t0 = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10)
    d = Decimal
    candles = [CandleData(open=d("110"), high=d("112"), low=d("95"), close=d("100"), timestamp=t0),
               CandleData(open=d("92"), high=d("105"), low=d("90"), close=d("104"), timestamp=t0 + timedelta(minutes=5))]
    assert usr.replay_history_candles(eng, SYMBOL, candles, forming_high)
    assert eng.setup.state == state


# --------------------------------------------------------------- 8-9. database and demat hiccups


def test_database_error_never_switches_a_leg_on_or_the_algo_off(monkeypatch):
    from app.strategy import algo_state

    def boom(*a, **k):
        raise OperationalError("timeout", None, Exception("db"))

    monkeypatch.setattr(algo_state, "_with_session", boom)
    assert algo_state.enabled_sides("u-x") == {"CE": False, "PE": False}
    assert "u-x" not in algo_state._SIDES_CACHE  # asked again next time
    monkeypatch.setitem(algo_state._RUNNING_CACHE, "u-x", (-1e9, True))
    assert algo_state.is_algo_running("u-x") is True


def _max_loss(uid):
    from app.live_account.service import clear_live_account_cache
    from app.risk.schemas import RiskSettingsUpdate
    from app.risk.service import update_risk_settings

    clear_live_account_cache(uid)
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        update_risk_settings(s, RiskSettingsUpdate(daily_max_loss=Decimal("50000"), square_off_time=dt_time(23, 59)))
        s.commit()


def test_resting_buy_is_placed_once_the_demat_can_be_read_again(live_user, monkeypatch):
    monkeypatch.setattr(live_resting, "ENTRY_RETRY_SECONDS", 0.0)
    monkeypatch.setattr("app.live_account.service._MIN_CALL_GAP_SECONDS", 0.0)
    uid, eng, fake = live_user
    _max_loss(uid)
    down = {"on": True}

    def hook(path, payload, real):
        if path.endswith("/getPosition") and down["on"]:
            raise TimeoutError("proxy slow")
        return real()

    wrap(fake, hook)
    _valid_setup(eng)
    fake.trade("104")
    passes(2)
    assert fake.placed == []
    down["on"] = False
    passes()
    assert [p["ordertype"] for p in fake.placed] == ["STOPLOSS_LIMIT"]


def test_breakout_keeps_the_resting_buy_when_the_check_cannot_be_made(live_user, monkeypatch):
    uid, eng, fake = live_user
    ts = _valid_setup(eng)
    fake.trade("104")
    passes()
    monkeypatch.setattr("app.risk.guard.new_entry_block_reason",
                        lambda *a, **k: "Daily max loss cannot be checked (demat P&L unavailable): no new entries")
    fake.trade("105")
    eng.process_tick(Decimal("105.5"), ts)
    handle_strategy_signals(eng, _tick("105.5", ts), user_id=uid, side="CE", lots=2)
    _confirmations_done()
    assert algo_position(eng) and fake.net[SYMBOL] == 130 and market_sells(fake) == []


# --------------------------------------------------------------- 12. other brokers


@pytest.mark.parametrize("broker", [BrokerType.ZERODHA, BrokerType.MOTILAL_OSWAL])
def test_other_brokers_never_pretend_to_place_a_live_order(broker):
    reg = reg_mod.MultiBrokerRegistry(sandbox=True)
    adapter = reg.get_adapter(broker)
    adapter._connected = True
    req = BrokerOrderRequest(trading_symbol=SYMBOL, side=OrderSide.BUY, quantity=65, price=Decimal("100"))
    with pytest.raises(PermissionError, match="NOT placed"):
        adapter.place_order(req, is_live=True)
    assert adapter.place_order(req, is_live=False).order_status.value == "FILLED"  # PAPER unchanged
    reg.set_selected_broker(broker)
    with pytest.raises(ValueError, match="Angel One"):
        reg.enable_live_trading(confirmation=True)


def test_broker_cannot_be_changed_while_live(live_client):
    client, csrf, uid, _eng, _fake = live_client
    r = client.put("/api/v1/brokers/active", json={"broker": "ZERODHA"}, headers=csrf)
    assert r.status_code == 409 and "Angel One only" in r.json()["detail"]
    assert get_user_broker_registry(uid).selected_broker == BrokerType.ANGEL_ONE


# --------------------------------------------------------------- 13. shared feed


@pytest.fixture
def shared_feed(monkeypatch):
    stopped, moved = [], []
    monkeypatch.setattr(angel_one_feed, "stop", lambda: stopped.append(1))
    monkeypatch.setattr(angel_one_feed, "reconnect", lambda: moved.append(1))
    monkeypatch.setattr(angel_one_feed, "_running", True)
    monkeypatch.setattr(reg_mod, "_user_broker_registries", {})
    yield stopped, moved
    monkeypatch.undo()
    angel_one_feed.configure(None, None, None, None)


def test_disconnect_does_not_stop_the_feed_others_use(shared_feed, monkeypatch):
    from app.market_data import routes as md

    stopped, moved = shared_feed
    others = ["other"]
    monkeypatch.setattr(md, "_feed_users", lambda u: others)
    angel_one_feed.configure("J", "F", "K", "OTHERS_LOGIN")
    md.release_feed("me", "MY_LOGIN")
    assert not stopped and not moved  # the feed runs on the other login

    angel_one_feed.configure("J", "F", "K", "MY_LOGIN")
    reg = reg_mod.MultiBrokerRegistry(sandbox=True)
    reg._adapters[BrokerType.ANGEL_ONE] = _live_adapter()
    reg_mod._user_broker_registries["other"] = reg
    md.release_feed("me", "MY_LOGIN")
    assert moved == [1] and not stopped and angel_one_feed._client_code == "TEST01"

    others.clear()
    md.release_feed("me", "MY_LOGIN")
    assert stopped == [1]


def test_stop_feed_is_refused_while_needed(live_client, monkeypatch):
    from fastapi import HTTPException

    from app.market_data import routes as md

    _client, _csrf, uid, eng, fake = live_client
    stopped = []
    monkeypatch.setattr(angel_one_feed, "stop", lambda: stopped.append(1))
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        monkeypatch.setattr(md, "_feed_users", lambda u: ["other"])
        with pytest.raises(HTTPException) as exc:
            md.stop_angel_one_feed(s)
        assert exc.value.status_code == 409 and not stopped
        monkeypatch.setattr(md, "_feed_users", lambda u: [])
        open_position(uid, eng, fake)
        with pytest.raises(HTTPException):
            md.stop_angel_one_feed(s)
        eng.setup.has_active_position = False
        assert md.stop_angel_one_feed(s)["success"] and stopped


# --------------------------------------------------------------- 14. Square Off button, alerts, health


@pytest.fixture
def exit_client(live_client):
    client, csrf, uid, eng, fake = live_client
    from app.auth import routes as auth_routes
    from app.live_account.routes import router
    from fastapi import Depends

    client.app.include_router(router, dependencies=[Depends(auth_routes.require_authenticated_user)])
    return client, csrf, uid, eng, fake


def test_square_off_button_sells_the_algo_position(exit_client):
    client, csrf, uid, eng, fake = exit_client
    url = f"/api/v1/live/positions/exit?instrument_identifier={SYMBOL}"
    r = client.post(url, headers=csrf)
    assert r.status_code == 409 and "not opened by the algo" in r.json()["detail"]
    open_position(uid, eng, fake)
    rows = client.get("/api/v1/live/portfolio/summary", headers=csrf).json()["open_positions"]
    assert rows[0]["algo_position"] and rows[0]["stop_loss_price"] == "89.50" and rows[0]["target_price"] == "117.00"
    r = client.post(url, headers=csrf)
    assert r.status_code == 200 and r.json()["status"] == "FILLED"
    assert fake.net[SYMBOL] == 0 and fake.orders["ORD2"]["orderstatus"] == "cancelled"
    assert eng.setup.state == ThreeCandleState.POSITION_CLOSED and eng.setup.data_feed_valid  # algo keeps running
    assert real_exposure(uid) == []


def test_square_off_button_reports_a_refused_sell(exit_client):
    client, csrf, uid, eng, fake = exit_client
    open_position(uid, eng, fake)
    fake.outcomes = ["rejected"]
    r = client.post(f"/api/v1/live/positions/exit?instrument_identifier={SYMBOL}", headers=csrf)
    assert r.status_code == 409 and "NOT sold" in r.json()["detail"] and eng.setup.has_active_position


@pytest.fixture
def mails(monkeypatch):
    sent = []
    live_alerts._LAST.clear()
    live_alerts._COUNT.clear()
    live_monitor.reset()

    class _Now:  # run the mail thread at once
        def __init__(self, target, **_k):
            self.start = target

    monkeypatch.setattr(live_alerts, "threading", type("T", (), {"Thread": _Now}))
    monkeypatch.setattr(live_alerts, "_mail_configured", lambda: True)
    monkeypatch.setattr("app.auth.routes._send_email", lambda to, subject, body, html_body=None: sent.append((to, subject, body)) or True)
    yield sent
    live_monitor.reset()


def test_refused_stop_loss_is_mailed_once_to_the_user(live_user, mails):
    uid, eng, fake = live_user
    ts = open_position(uid, eng, fake)
    fake.outcomes = ["rejected", "rejected"]
    sl_tick(uid, eng, ts, "80", 30, fake)
    sl_tick(uid, eng, ts, "79", 33, fake)
    assert len(mails) == 1
    to, subject, body = mails[0]
    assert to == "livex1@example.com" and "SELL not done" in subject and SYMBOL in body


def test_expired_login_is_shown_and_mailed_after_two_failures(live_user, mails, monkeypatch):
    uid, _eng, _fake = live_user
    monkeypatch.setattr(live_monitor, "_feed_problem", lambda u: None)
    dead = _live_adapter(reply={"success": False, "message": "Invalid Token", "errorCode": "AG8001"})
    live_monitor.check_user(uid, dead)
    assert live_monitor.problems(uid) == [] and not mails
    live_monitor.check_user(uid, dead)
    assert live_monitor.problems(uid)[0]["kind"] == "login" and len(mails) == 1
    live_monitor.check_user(uid, dead)
    assert len(mails) == 1
    live_monitor.check_user(uid, _live_adapter())
    assert live_monitor.problems(uid) == [] and "works again" in mails[-1][1]


def test_monitor_checks_only_live_users_in_market_hours(live_user, monkeypatch):
    uid, _eng, _fake = live_user
    live_monitor.reset()
    seen = []
    monkeypatch.setattr(live_monitor, "check_user", lambda u, a: seen.append(u))
    open_at = datetime(2026, 12, 23, 11, 0, tzinfo=IST)
    live_monitor.check_all(open_at.replace(hour=20))
    assert uid not in seen
    get_user_broker_registry(uid)._live_trading_enabled = False
    live_monitor.check_all(open_at)
    assert uid not in seen
    get_user_broker_registry(uid)._live_trading_enabled = True
    live_monitor.check_all(open_at)
    assert uid in seen


def test_live_algo_does_not_start_with_a_dead_login(live_client, monkeypatch):
    client, csrf, uid, _eng, fake = live_client
    monkeypatch.setattr("app.strategy.routes._assert_algo_start_allowed", lambda db: None)
    wrap(fake, lambda path, payload, real: {"success": False, "message": "Invalid Token", "errorCode": "AG8001"}
         if path.endswith("getProfile") else real())
    r = client.post("/api/v1/strategy/automation/start", headers=csrf, json={"ce_strike": 25500, "pe_strike": 25500})
    assert r.status_code == 409 and "connect it again" in r.json()["detail"]


def test_positions_are_read_again_after_an_order(live_user):
    uid, eng, fake = live_user
    fake.fetch_positions()
    assert fake.recent_or_fetch("getPosition")["data"] == []
    open_position(uid, eng, fake)
    assert fake.recent_or_fetch("getPosition")["data"][0]["netqty"] == "130"
