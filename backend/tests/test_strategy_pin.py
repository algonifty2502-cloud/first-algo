"""One PIN, chosen by the owner, opens the strategy; without it no answer of the server shows it."""
from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from app.auth import routes as auth
from app.strategy import access
from tests.test_square_off import create_test_app, setup_user

PIN = "test-4821"
URL = "/api/v1/strategy/access"
SECRETS = re.compile(r"\bC[123]\b|c1_|c2_|c3_|candle_[123]|andle|breakout|three_candle|ce_setup|pe_setup|\bred\b|green|volume_rule", re.I)


@pytest.fixture
def app(monkeypatch):
    app, factory, engine = create_test_app(monkeypatch)
    paths = {getattr(r, "path", "") for r in app.routes}
    if URL not in paths:
        app.include_router(access.router)
    monkeypatch.setattr(auth.settings, "strategy_pin", PIN)
    yield app
    engine.dispose()


def _user(app, name):
    client = TestClient(app, base_url="http://testserver")
    user, csrf = setup_user(client, name.title(), name, f"{name.lower()}@example.com")
    return client, csrf, user["id"]


def _status(client):
    r = client.get("/api/v1/strategy/automation/status")
    assert r.status_code == 200
    return r.json()


def test_locked_status_and_endpoints_show_nothing_of_the_strategy(app):
    client, csrf, _uid = _user(app, "LOCKED1")
    s = _status(client)
    assert s["strategy_open"] is False and s["automation"] and "auto_strike" in s and "reason" in s
    text = json.dumps({k: v for k, v in s.items() if k != "reason"})
    assert not SECRETS.search(text), SECRETS.search(text)
    for method, url in (("GET", "three-candle/status"), ("GET", "patterns?instrument_id=x"), ("POST", "three-candle/reset"),
                        ("POST", "three-candle/tick"), ("POST", "three-candle/candle")):
        body = None if method == "GET" else {"price": "1", "open": "1", "high": "1", "low": "1", "close": "1",
                                             "timestamp": "2026-12-24T04:00:00Z"}
        assert client.request(method, f"/api/v1/strategy/{url}", headers=csrf, json=body).status_code == 403, url


def test_right_pin_opens_it_for_this_user_in_this_browser_only(app):
    client, csrf, _uid = _user(app, "OWNER1")
    other, _csrf2, _uid2 = _user(app, "OTHER1")
    assert client.get(URL).json() == {"open": False, "configured": True}
    assert client.post(URL, headers=csrf, json={"pin": f" {PIN} "}).json()["open"] is True
    assert _status(client)["ce_setup"]["levels"] is not None and _status(client)["strategy_open"] is True
    assert client.get("/api/v1/strategy/three-candle/status").status_code == 200
    assert _status(other)["strategy_open"] is False
    other.cookies.set(access.COOKIE, client.cookies.get(access.COOKIE))  # a copied cookie is another user's
    assert _status(other)["strategy_open"] is False
    assert client.post(f"{URL}/keep", headers=csrf).json()["open"] is True
    assert client.delete(URL, headers=csrf).json()["open"] is False
    assert _status(client)["strategy_open"] is False
    assert client.post(f"{URL}/keep", headers=csrf).json()["open"] is False  # an ended one is not renewed


def test_new_pin_sign_out_and_time_lock_it_again(app, monkeypatch):
    client, csrf, uid = _user(app, "AGAIN1")

    def enter(pin):
        return client.post(URL, headers=csrf, json={"pin": pin}).status_code

    assert enter(PIN) == 200
    monkeypatch.setattr(auth.settings, "strategy_pin", "another-7755")
    assert _status(client)["strategy_open"] is False
    assert enter("another-7755") == 200
    with monkeypatch.context() as m:
        m.setattr(access, "OPEN_MINUTES", -1)
        request = type("R", (), {"cookies": {access.COOKIE: auth._jwt(type("U", (), {"id": uid}), access._mark(), "strategy",
                                                                      access.timedelta(minutes=-1))}})()
        assert access.is_open(request, uid) is False
    assert client.post("/api/v1/auth/logout", headers=csrf).status_code == 200
    assert not client.cookies.get(access.COOKIE)


def test_five_wrong_pins_stop_the_user_and_a_right_one_starts_over(app):
    client, csrf, _uid = _user(app, "GUESS1")

    def enter(pin):
        r = client.post(URL, headers=csrf, json={"pin": pin})
        return r.status_code, r.json().get("detail", "")

    assert [enter("0000")[0] for _ in range(4)] == [403] * 4
    assert enter(PIN)[0] == 200
    said = [enter("0000") for _ in range(5)]
    assert said[0][1] == "Wrong PIN. 4 tries left." and said[3][1] == "Wrong PIN. 1 try left."
    assert enter(PIN)[0] == 429  # even the right one waits now
    other, csrf2, _ = _user(app, "GUESS2")
    assert other.post(URL, headers=csrf2, json={"pin": PIN}).status_code == 200


def test_many_accounts_cannot_guess_together(app, monkeypatch):
    monkeypatch.setattr(access, "ALL_TRIES", 3)
    a, ca, _ = _user(app, "MANY1")
    b, cb, _ = _user(app, "MANY2")
    for client, csrf in ((a, ca), (b, cb), (a, ca)):
        assert client.post(URL, headers=csrf, json={"pin": "0000"}).status_code == 403
    assert b.post(URL, headers=cb, json={"pin": PIN}).status_code == 429


@pytest.mark.parametrize("pin", ["", "  ", "12"])
def test_without_a_proper_pin_it_stays_locked(app, monkeypatch, pin):
    monkeypatch.setattr(auth.settings, "strategy_pin", pin)
    client, csrf, _uid = _user(app, "NOPIN1")
    assert client.get(URL).json() == {"open": False, "configured": False}
    assert client.post(URL, headers=csrf, json={"pin": pin or "x"}).status_code == 503
    assert _status(client)["strategy_open"] is False


def test_order_messages_stay_visible_when_locked():
    status = {"automation": "active", "ce_setup": {"status_message": "Live BUY order rejected (X): no funds"},
              "pe_setup": {"status_message": "Waiting for first red candle"}, "three_candle_setup": None, "reason": "ok"}
    assert access.hide_strategy(status) == {
        "automation": "active", "reason": "ok", "order_messages": ["Live BUY order rejected (X): no funds"]}
