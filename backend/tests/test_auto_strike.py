"""Auto-strike: a running leg's strike follows the ATM in full hundreds, except while a trade can come out of it."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.market_data import official_candles
from app.strategy import auto_strike
from app.strategy.three_candle_engine import ThreeCandleState
from tests.test_algo_sides import dual_user  # noqa: F401


@pytest.mark.parametrize("atm,ce,pe", [
    (25500, 25500, 25500),  # a full hundred: the ATM itself
    (25450, 25500, 25400),  # else the next full hundred out of the money
    (25850, 25900, 25800),
    (25900, 25900, 25900),
])
def test_strike_of_an_atm(atm, ce, pe):
    assert (auto_strike.leg_strike("CE", atm), auto_strike.leg_strike("PE", atm)) == (ce, pe)


def test_old_strike_in_or_out_of_the_money_makes_no_difference():
    for old in (25000, 25450, 25600, 26000):
        assert auto_strike.target_strike("CE", old, 25500) == 25500
        assert auto_strike.target_strike("PE", old, 25450) == 25400
    assert auto_strike.target_strike("CE", 25500.0, 25450) is None  # already there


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
    auto_strike._LAST_MOVE.clear()
    auto_strike._RETRY_AT.clear()
    official_candles.clear_gates()
    yield user_id, factory, subscribed
    algo_state._AUTO_CACHE.pop(user_id, None)
    official_candles.clear_gates()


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


def _tick(user_id, spot):
    auto_strike.on_index_tick(Decimal(spot))
    _wait_idle()
    return _strikes(user_id)


def _engine(user_id, side="CE"):
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    return get_user_dual_strategy_engines(user_id)[side]


def test_running_ce_follows_the_atm_and_pe_is_untouched(running):
    from app.audit.models import SystemLogRecord
    from app.strategy.algo_state import AlgoRunStateRecord, set_auto_strike

    user_id, factory, subscribed = running
    assert _strikes(user_id) == (25900, 25600)
    set_auto_strike(user_id, True, False)

    assert _tick(user_id, "25880.00") == (25900, 25600)  # ATM 25900: already there
    assert _tick(user_id, "25851.20") == (25900, 25600)  # ATM 25850 -> 25900 as well
    assert _tick(user_id, "25951.20") == (26000, 25600)  # ATM 25950 -> 26000
    assert "8260001" in subscribed
    assert _engine(user_id).setup.selected_contract_id == "NIFTY15DEC2626000CE"

    with factory() as s:
        s.info["user_id"] = user_id
        rec = s.scalar(select(AlgoRunStateRecord))
        assert float(rec.ce_strike) == 26000 and float(rec.pe_strike) == 25600  # survives a restart
        ev = s.scalar(select(SystemLogRecord).where(SystemLogRecord.event == "auto_strike_changed"))
        assert ev.details["new_strike"] == 26000 and ev.details["old_strike"] == 25900
        assert ev.message == "Auto-strike: NIFTY CE 25900 moved to 26000 (ATM 25950)."
    # The market falls: an out-of-the-money strike follows as well.
    assert _tick(user_id, "25600.00") == (25600, 25600)


def test_pe_takes_the_lower_full_hundred(running):
    from app.strategy.algo_state import set_auto_strike

    user_id, _factory, _subs = running
    set_auto_strike(user_id, False, True)
    assert _tick(user_id, "25540.00") == (25900, 25500)  # ATM 25550
    assert _tick(user_id, "25810.00") == (25900, 25800)


def test_first_move_is_at_once_going_straight_back_needs_five_points(running):
    from app.strategy.algo_state import set_auto_strike

    user_id, _factory, _subs = running
    set_auto_strike(user_id, True, True)
    assert _tick(user_id, "25524.95") == (25500, 25500)
    assert _tick(user_id, "25525.00")[0] == 25600         # ATM 25550: the same tick
    for swing in ("25524.95", "25525.05", "25520.05"):
        assert _tick(user_id, swing)[0] == 25600
    assert _tick(user_id, "25519.95")[0] == 25500         # five points past the place
    assert _tick(user_id, "25529.90")[0] == 25500
    assert _tick(user_id, "25530.00")[0] == 25600
    assert _tick(user_id, "25425.00") == (25500, 25400)   # another place: at once again (ATM 25450)
    assert _tick(user_id, "25474.90")[1] == 25400
    assert _tick(user_id, "25475.00")[1] == 25400         # the PE has its own place: 25475
    assert _tick(user_id, "25480.00")[1] == 25500


def test_new_strike_is_subscribed_before_the_leg_is_moved(running, monkeypatch):
    from app.strategy import user_strategy_registry as usr
    from app.strategy.algo_state import set_auto_strike

    user_id, _factory, subscribed = running
    set_auto_strike(user_id, True, False)
    seen = []
    real = usr.bind_user_dual_contracts
    monkeypatch.setattr(usr, "bind_user_dual_contracts", lambda **kw: (seen.append(list(subscribed)), real(**kw))[1])
    assert _tick(user_id, "26100")[0] == 26100
    assert "8261001" in seen[0]


def _ready(eng, state=ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT, minutes_ago=1):
    eng.setup.state = state
    eng.setup.c3_timestamp = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)


def test_strike_stays_while_the_setup_waits_for_its_buy(running):
    from app.strategy.algo_state import set_auto_strike

    user_id, _factory, _subs = running
    set_auto_strike(user_id, True, False)
    eng = _engine(user_id)
    for state in (ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT, ThreeCandleState.ENTRY_TRIGGERED,
                  ThreeCandleState.ORDER_PENDING):
        _ready(eng, state)
        assert _tick(user_id, "26200.00") == (25900, 25600)
        assert eng.setup.state == state
    eng.setup.state = ThreeCandleState.EXPIRED  # Candle 3 went by without a breakout
    assert _tick(user_id, "26200.00") == (26200, 25600)


def test_a_breakout_window_that_is_over_does_not_hold_the_strike(running):
    from app.strategy.algo_state import set_auto_strike

    user_id, _factory, _subs = running
    set_auto_strike(user_id, True, False)
    _ready(_engine(user_id), minutes_ago=6)
    assert _tick(user_id, "26200.00") == (26200, 25600)


def test_strike_stays_while_a_closed_candle_is_being_confirmed(running):
    from app.strategy.algo_state import set_auto_strike

    user_id, _factory, _subs = running
    set_auto_strike(user_id, True, False)
    gate = official_candles.leg_gate(user_id, "CE")
    gate.pending = True  # C2 may turn out valid in a second
    assert _tick(user_id, "26200.00") == (25900, 25600)
    gate.pending = False
    assert _tick(user_id, "26200.00") == (26200, 25600)


def test_setup_that_becomes_valid_at_the_last_moment_is_kept(running, monkeypatch):
    from app.strategy import user_strategy_registry as usr
    from app.strategy.algo_state import set_auto_strike

    user_id, _factory, _subs = running
    set_auto_strike(user_id, True, False)
    eng = _engine(user_id)
    real = usr.bind_user_dual_contracts

    def late(**kw):
        _ready(eng)  # after the last check, before the leg is moved
        return real(**kw)

    monkeypatch.setattr(usr, "bind_user_dual_contracts", late)
    monkeypatch.setattr("app.options.live_market_service.live_option_service.get_instrument_by_symbol",
                        lambda sym: {"symbol": sym, "token": "990101", "strike": 25900.0, "expiry_date": "2026-12-15"})
    assert _tick(user_id, "26200.00") == (25900, 25600)
    assert eng.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT


def test_a_strike_that_does_not_exist_is_not_asked_for_on_every_tick(running, monkeypatch):
    from app.options.live_market_service import live_option_service
    from app.strategy import user_strategy_registry as usr
    from app.strategy.algo_state import set_auto_strike

    user_id, _factory, _subs = running
    set_auto_strike(user_id, True, False)
    monkeypatch.setattr(live_option_service, "find_nearest_contract", lambda strike, expiry, t: {
        "symbol": "NIFTY15DEC2625950CE", "token": "7", "strike": 25950.0, "expiry_date": "2026-12-15"})
    calls = []
    real = usr.bind_user_dual_contracts
    monkeypatch.setattr(usr, "bind_user_dual_contracts", lambda **kw: (calls.append(1), real(**kw))[1])
    for _ in range(5):
        _tick(user_id, "26200.00")
    assert len(calls) == 1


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
    assert _strikes(user_id) == (26200, 25600)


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


def test_old_strikes_price_and_candle_never_reach_the_new_strike(running, monkeypatch):
    """The moment of the change: the leg stands on the new strike, a price of the old one still arrives."""
    from app.market_data import routes as md
    from app.market_data.angel_one_feed import LiveTick

    user_id, _factory, _subs = running
    monkeypatch.setattr(md, "_in_market_session", lambda dt: True)
    eng = _engine(user_id)
    old = eng.setup.selected_contract_id
    seen = []
    monkeypatch.setattr(eng, "process_tick", lambda price, *a, **k: seen.append(price))
    tick = LiveTick(token="990101", exchange_type=2, last_traded_price=Decimal("150"),
                    exchange_timestamp=datetime(2026, 12, 7, 4, 0, tzinfo=timezone.utc))
    md._strategy_tick_dispatcher(tick)
    assert seen == [Decimal("150")]
    eng.setup.selected_contract_id = "NIFTY15DEC2626000CE"
    md._strategy_tick_dispatcher(tick)
    assert len(seen) == 1
    eng.setup.has_active_position = True  # an open position always gets its prices
    md._strategy_tick_dispatcher(tick)
    assert len(seen) == 2
    eng.setup.has_active_position, eng.setup.selected_contract_id = False, old
