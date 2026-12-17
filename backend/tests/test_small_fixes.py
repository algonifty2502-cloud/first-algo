"""Small fixes: market-session gate, no NULL-user candle saves, real public IP header, TOTP secret safety."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.broker import proxy as broker_proxy
from app.broker.angel_one import AngelOneAdapter, compute_totp
from app.market_data.routes import _in_market_session
from app.strategy.three_candle_engine import ThreeCandleState
from tests.test_algo_sides import CE_TOK, _open_symbols, _tick, dual_user  # noqa: F401

UTC = timezone.utc


# ----------------------------------------------------------------- market session


def test_market_session_window():
    mon = datetime(2026, 12, 7, tzinfo=UTC)  # Monday
    ist = lambda h, m: mon + timedelta(hours=h - 5, minutes=m - 30)  # noqa: E731  (IST -> UTC)
    assert _in_market_session(ist(9, 15)) is True
    assert _in_market_session(ist(15, 29)) is True
    assert _in_market_session(ist(9, 14)) is False   # pre-open
    assert _in_market_session(ist(15, 30)) is False  # closed
    assert _in_market_session(datetime(2026, 12, 12, 5, 0, tzinfo=UTC)) is False  # Saturday


def test_pre_open_ticks_never_build_a_setup(dual_user):
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, factory = dual_user
    t = datetime(2026, 12, 7, 3, 20, tzinfo=UTC)  # 08:50 IST, pre-open
    # A red, then a valid green candle, then a breakout: all before 09:15.
    for i, px in enumerate(("150", "152", "145", "146")):
        _tick(CE_TOK, px, t + timedelta(seconds=i * 10))
    for i, px in enumerate(("144", "150", "143", "149")):
        _tick(CE_TOK, px, t + timedelta(minutes=5, seconds=i * 10))
    _tick(CE_TOK, "150.50", t + timedelta(minutes=10, seconds=1))
    eng = get_user_dual_strategy_engines(user_id)["CE"]
    assert eng.setup.state == ThreeCandleState.IDLE
    assert _open_symbols(factory, user_id) == set()


# ----------------------------------------------------------------- candle saves


def test_completed_candle_is_not_saved_without_a_user(monkeypatch):
    from app.market_data import candle_aggregator as agg_mod

    calls = []
    monkeypatch.setattr(agg_mod, "persist_candles", lambda *a, **k: calls.append(a), raising=False)
    monkeypatch.setattr("app.strategy.user_strategy_registry.get_active_user_strategy_engines", lambda: {})
    monkeypatch.setattr("app.strategy.user_strategy_registry.get_active_dual_engine_contexts", lambda: [])
    candle = agg_mod.Candle(
        instrument_id="NIFTY15DEC2625800CE", timestamp=datetime(2026, 12, 7, 4, 0, tzinfo=UTC),
        open=Decimal("1"), high=Decimal("2"), low=Decimal("1"), close=Decimal("2"), volume=0,
    ) if hasattr(agg_mod, "Candle") else None
    agg_mod.candle_aggregator._persist_completed_candle("NIFTY15DEC2625800CE", candle)
    assert calls == []


# ----------------------------------------------------------------- public IP header


def test_public_ip_header_prefers_proxy_then_setting_then_detected(monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setattr(broker_proxy, "detected_public_ip", lambda timeout=3.0: "198.51.100.9")
    a = AngelOneAdapter(sandbox=False)
    monkeypatch.setattr(get_settings(), "angel_one_static_ip", "")
    assert a._static_ip() == "198.51.100.9"            # nothing configured: this server's real IP
    monkeypatch.setattr(get_settings(), "angel_one_static_ip", "203.0.113.7")
    assert a._static_ip() == "203.0.113.7"             # configured IP
    a._proxy = {"host": "139.59.10.20", "port": 8888, "username": "", "password": ""}
    assert a._static_ip() == "139.59.10.20"            # the user's proxy wins


def test_detected_ip_falls_back_without_caching_when_lookup_fails(monkeypatch):
    monkeypatch.setattr(broker_proxy, "_DETECTED_IP", None)

    def _fail(*a, **k):
        raise OSError("no network")

    monkeypatch.setattr(broker_proxy.urllib.request, "urlopen", _fail)
    ip = broker_proxy.detected_public_ip(timeout=0.1)
    assert ip and ip != "106.215.155.225"
    assert broker_proxy._DETECTED_IP is None  # the real lookup is tried again next time


# ----------------------------------------------------------------- TOTP


def test_totp_never_returns_the_secret():
    assert compute_totp("123456") == "123456"
    code = compute_totp("JBSWY3DPEHPK3PXP")
    assert len(code) == 6 and code.isdigit()
    assert compute_totp("not-a-base32-secret!!") == ""


def test_login_with_undecodable_totp_sends_nothing(monkeypatch):
    a = AngelOneAdapter(sandbox=False)
    sent = []
    monkeypatch.setattr(a, "_open", lambda req, timeout: sent.append(req))
    res = a.authenticate({"api_key": "k", "client_code": "AB1234", "password": "1234", "totp": "bad secret!!"})
    assert res.success is False and res.error == "INVALID_TOTP"
    assert sent == []
