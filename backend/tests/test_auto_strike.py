"""Auto-strike: a running leg's strike that goes ITM moves to ATM + 100 (CE) / ATM - 100 (PE)."""
from __future__ import annotations

import time
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.strategy import auto_strike
from tests.test_algo_sides import dual_user  # noqa: F401


def test_rule_matches_the_example():
    # ATM 25600, CE 25700 (OTM). ATM moves to 25750 -> 25700 is ITM -> 25850.
    assert auto_strike.target_strike("CE", 25700, 25600) is None
    assert auto_strike.target_strike("CE", 25700, 25750) == 25850
    assert auto_strike.target_strike("CE", 25750, 25750) is None  # at the money: unchanged
    assert auto_strike.target_strike("CE", 25900, 25750) is None  # OTM: unchanged
    # PE mirror: ITM when the strike is above ATM.
    assert auto_strike.target_strike("PE", 25500, 25600) is None
    assert auto_strike.target_strike("PE", 25500, 25450) == 25350
    assert auto_strike.target_strike("PE", 25450, 25450) is None


def test_atm_is_nearest_50_like_the_overview():
    assert auto_strike.atm_strike(Decimal("25977.95")) == 26000
    assert auto_strike.atm_strike(Decimal("25724.99")) == 25700
    assert auto_strike.atm_strike(Decimal("25725.00")) == 25750  # half rounds up, as Math.round
    assert auto_strike.atm_strike("25774.90") == 25750


@pytest.fixture()
def running(monkeypatch, dual_user):
    from app.options.live_market_service import live_option_service
    from app.strategy import algo_state

    user_id, factory = dual_user

    def _inst(strike, t):
        s = int(round(float(strike)))
        return {"symbol": f"NIFTY15DEC26{s}{t}", "token": f"8{s}{1 if t == 'CE' else 2}",
                "strike": float(s), "expiry_date": "2026-12-15"}

    monkeypatch.setattr(live_option_service, "find_nearest_contract", lambda strike, expiry, t: _inst(strike, t))
    monkeypatch.setattr(live_option_service, "get_instrument_by_symbol", lambda sym: None)
    subscribed: list[str] = []
    from app.market_data.angel_one_feed import angel_one_feed

    monkeypatch.setattr(angel_one_feed, "subscribe", lambda tok, **kw: subscribed.append(str(tok)))
    yield user_id, factory, subscribed
    algo_state._AUTO_CACHE.pop(user_id, None)


def _wait_idle(timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with auto_strike._IN_FLIGHT_LOCK:
            if not auto_strike._IN_FLIGHT:
                return
        time.sleep(0.01)
    raise AssertionError("auto-strike move still running")


def _strikes(user_id):
    from app.strategy.user_strategy_registry import get_user_dual_bindings

    b = get_user_dual_bindings(user_id)
    return int(b["CE"]["strike"]), int(b["PE"]["strike"])


def test_running_ce_moves_when_itm_and_pe_untouched(running):
    from app.audit.models import SystemLogRecord
    from app.strategy.algo_state import AlgoRunStateRecord, set_auto_strike

    user_id, factory, subscribed = running
    assert _strikes(user_id) == (25900, 25600)
    set_auto_strike(user_id, True, False)

    auto_strike.on_index_tick(Decimal("25880.00"))  # ATM 25900: CE 25900 at the money -> no move
    _wait_idle()
    assert _strikes(user_id) == (25900, 25600)

    auto_strike.on_index_tick(Decimal("25951.20"))  # ATM 25950: CE 25900 ITM -> 26050
    _wait_idle()
    assert _strikes(user_id) == (26050, 25600)
    assert "8260501" in subscribed

    with factory() as s:
        s.info["user_id"] = user_id
        rec = s.scalar(select(AlgoRunStateRecord))
        assert float(rec.ce_strike) == 26050 and float(rec.pe_strike) == 25600  # survives a restart
        ev = s.scalar(select(SystemLogRecord).where(SystemLogRecord.event == "auto_strike_changed"))
        assert ev is not None and ev.details["new_strike"] == 26050 and ev.details["old_strike"] == 25900


def test_pe_moves_down_when_itm(running):
    from app.strategy.algo_state import set_auto_strike

    user_id, _factory, _subs = running
    set_auto_strike(user_id, False, True)
    auto_strike.on_index_tick(Decimal("25540.00"))  # ATM 25550: PE 25600 ITM -> 25450
    _wait_idle()
    assert _strikes(user_id) == (25900, 25450)


def test_switch_off_never_moves(running):
    user_id, _factory, _subs = running
    auto_strike.on_index_tick(Decimal("26200.00"))
    _wait_idle()
    assert _strikes(user_id) == (25900, 25600)


def test_open_position_is_not_moved(running):
    from app.strategy.algo_state import set_auto_strike
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, _factory, _subs = running
    set_auto_strike(user_id, True, False)
    eng = get_user_dual_strategy_engines(user_id)["CE"]
    eng.setup.has_active_position = True
    try:
        auto_strike.on_index_tick(Decimal("26200.00"))
        _wait_idle()
        assert _strikes(user_id) == (25900, 25600)
    finally:
        eng.setup.has_active_position = False
    # Position closed: the next tick moves it.
    auto_strike.on_index_tick(Decimal("26200.00"))
    _wait_idle()
    assert _strikes(user_id) == (26300, 25600)


def test_paused_algo_is_not_moved_by_server(running):
    from app.strategy.algo_state import set_auto_strike
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, _factory, _subs = running
    set_auto_strike(user_id, True, True)
    engines = get_user_dual_strategy_engines(user_id)
    for e in engines.values():
        e.setup.data_feed_valid = False
    auto_strike.on_index_tick(Decimal("26200.00"))
    _wait_idle()
    assert _strikes(user_id) == (25900, 25600)


def test_switch_api_and_persistence(running):
    from app.strategy import algo_state
    from app.strategy.routes import AutoStrikeRequest, set_automation_auto_strike

    user_id, factory, _subs = running
    with factory() as s:
        s.info["user_id"] = user_id
        res = set_automation_auto_strike(AutoStrikeRequest(ce_auto_strike=True, pe_auto_strike=False), s)
    assert res["auto_strike"] == {"CE": True, "PE": False}
    algo_state._AUTO_CACHE.clear()  # restart
    with factory() as s:
        s.info["user_id"] = user_id
        assert algo_state.auto_strike_sides(user_id, s) == {"CE": True, "PE": False}
    assert algo_state.auto_strike_sides(None) == {"CE": False, "PE": False}
