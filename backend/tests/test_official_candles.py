"""CE / PE legs use Angel One's own 5-minute OHLC, not the tick-built candle."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.market_data import official_candles
from app.strategy.three_candle_engine import ThreeCandleState
from tests.test_algo_sides import CE_TOK, CE_SYM, T_C1, T_C2, T_C3, _open_symbols, _tick, dual_user  # noqa: F401

# Angel One's real candles: extremes the LTP ticks never showed.
OFFICIAL = {
    "2026-12-07 09:15": {"open": 150.05, "high": 152.70, "low": 144.55, "close": 146.00},  # C1 red
    "2026-12-07 09:20": {"open": 144.00, "high": 150.40, "low": 142.95, "close": 149.00},  # C2 green
}


class FakeAngel:
    def __init__(self, bars=OFFICIAL, delay=0.0):
        self.bars = bars
        self.delay = delay
        self.calls = []

    def _smartapi_request(self, path, payload=None, method="GET", timeout=10.0):
        assert path.endswith("/getCandleData") and method == "POST"
        from_date = payload["fromdate"]
        self.calls.append((payload["symboltoken"], from_date, payload["todate"]))
        time.sleep(self.delay)
        bar = self.bars.get(from_date)
        if bar is None:
            return {"status": True, "data": []}
        hh, mm = from_date[-5:].split(":")
        ts = f"{from_date[:10]}T{hh}:{mm}:00+05:30"
        return {"status": True, "data": [[ts, bar["open"], bar["high"], bar["low"], bar["close"], 1000]]}


@pytest.fixture()
def angel(monkeypatch, dual_user):
    from app.strategy.algo_state import set_enabled_sides

    user_id, factory = dual_user
    set_enabled_sides(user_id, True, False)  # CE leg only keeps the test focused
    fake = FakeAngel()
    monkeypatch.setattr(official_candles, "FIRST_FETCH_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(official_candles, "RETRY_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(official_candles, "source_available", lambda uid: True)
    monkeypatch.setattr(official_candles, "_live_adapter", lambda uid: fake)
    official_candles.clear_gates()
    yield user_id, factory, fake
    official_candles.clear_gates()


def _settle(user_id, side="CE", timeout=5.0):
    gate = official_candles.leg_gate(user_id, side)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with gate.lock:
            if not gate.pending:
                return
        time.sleep(0.01)
    raise AssertionError("leg still waiting for official candle")


def _feed(ticks, start, user_id):
    for i, px in enumerate(ticks):
        _tick(CE_TOK, px, start + timedelta(seconds=i * 10))
        _settle(user_id)


def test_levels_come_from_angel_candles_not_ticks(angel):
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, factory, fake = angel
    _feed(("150.00", "152.00", "145.00", "146.00"), T_C1, user_id)
    _feed(("144.00", "150.00", "143.00", "149.00"), T_C2, user_id)
    _tick(CE_TOK, "150.30", T_C3)  # closes C2; above the tick high 150.00, below the real high 150.40
    _settle(user_id)

    eng = get_user_dual_strategy_engines(user_id)["CE"]
    s = eng.setup
    assert (s.c1.open, s.c1.high, s.c1.low, s.c1.close) == (Decimal("150.05"), Decimal("152.7"), Decimal("144.55"), Decimal("146"))
    assert (s.c2.high, s.c2.low) == (Decimal("150.4"), Decimal("142.95"))
    assert s.entry_trigger_level == Decimal("150.4")
    assert s.stop_loss_level == Decimal("142.45")  # official C2 low 142.95 - 0.50
    # 150.30 would have been a breakout against the tick candle (150.00) but is not against 150.40.
    assert s.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert _open_symbols(factory, user_id) == set()

    _tick(CE_TOK, "150.45", T_C3 + timedelta(seconds=3))
    assert _open_symbols(factory, user_id) == {CE_SYM}
    assert {c[1] for c in fake.calls} == {"2026-12-07 09:15", "2026-12-07 09:20"}


def test_ticks_during_fetch_are_held_and_replayed_in_order(angel):
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, factory, fake = angel
    _feed(("150.00", "152.00", "145.00", "146.00"), T_C1, user_id)
    _feed(("144.00", "150.00", "143.00", "149.00"), T_C2, user_id)
    fake.delay = 0.4  # Angel One answers slowly
    _tick(CE_TOK, "149.50", T_C3)          # closes C2, starts the hold
    _tick(CE_TOK, "150.60", T_C3 + timedelta(seconds=1))  # breakout tick arrives while held
    assert official_candles.leg_gate(user_id, "CE").pending is True
    assert _open_symbols(factory, user_id) == set()
    _settle(user_id)
    eng = get_user_dual_strategy_engines(user_id)["CE"]
    assert eng.setup.entry_trigger_level == Decimal("150.4")
    assert _open_symbols(factory, user_id) == {CE_SYM}  # replayed breakout executed


def test_falls_back_to_tick_candle_when_angel_has_none(angel, monkeypatch):
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, _factory, fake = angel
    fake.bars = {}
    monkeypatch.setattr(official_candles, "DEADLINE_SECONDS", 0.2)
    _feed(("150.00", "152.00", "145.00", "146.00"), T_C1, user_id)
    _tick(CE_TOK, "144.00", T_C2)
    _settle(user_id)
    c1 = get_user_dual_strategy_engines(user_id)["CE"].setup.c1
    assert (c1.high, c1.low) == (Decimal("152.00"), Decimal("145.00"))
    assert official_candles.leg_gate(user_id, "CE").last_source.startswith("ticks")


def test_open_position_is_never_held(angel):
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, factory, fake = angel
    _feed(("150.00", "152.00", "145.00", "146.00"), T_C1, user_id)
    _feed(("144.00", "150.00", "143.00", "149.00"), T_C2, user_id)
    _tick(CE_TOK, "150.50", T_C3)
    _settle(user_id)
    assert _open_symbols(factory, user_id) == {CE_SYM}
    # Next bucket closes with the position open: SL acts on that very tick, the leg is not held.
    # (The official candle is still read in the background for a missed target / SL touch.)
    _tick(CE_TOK, "142.00", T_C3 + timedelta(minutes=5))
    assert official_candles.leg_gate(user_id, "CE").pending is False
    assert get_user_dual_strategy_engines(user_id)["CE"].setup.state == ThreeCandleState.POSITION_CLOSED


def test_fetch_picks_exactly_the_closed_bucket():
    from datetime import datetime, timezone

    class Multi:
        def _smartapi_request(self, path, payload=None, method="GET", timeout=10.0):
            assert payload["fromdate"] == "2026-12-14 12:55" and payload["todate"] == "2026-12-14 13:00"
            assert payload["interval"] == "FIVE_MINUTE" and payload["exchange"] == "NFO"
            return {"status": True, "data": [
                ["2026-12-14T12:50:00+05:30", 140.0, 142.0, 136.0, 137.3, 10],
                ["2026-12-14T12:55:00+05:30", 137.30, 141.70, 126.95, 134.35, 44565],
                ["2026-12-14T13:00:00+05:30", 134.35, 135.0, 133.0, 134.0, 5],  # still forming
            ]}

    bucket = datetime(2026, 12, 14, 7, 25, tzinfo=timezone.utc)  # 12:55 IST
    c = official_candles.fetch_official_candle(Multi(), "1234", bucket)
    assert (c.open, c.high, c.low, c.close, c.volume) == (
        Decimal("137.3"), Decimal("141.7"), Decimal("126.95"), Decimal("134.35"), 44565)
    assert c.timestamp == bucket


def test_fetch_returns_none_until_angel_serves_the_bucket():
    from datetime import datetime, timezone

    class Empty:
        def _smartapi_request(self, *a, **k):
            return {"status": True, "data": [["2026-12-14T12:50:00+05:30", 1, 2, 0.5, 1.5, 0]]}

    assert official_candles.fetch_official_candle(Empty(), "1", datetime(2026, 12, 14, 7, 25, tzinfo=timezone.utc)) is None


# ----------------------------------------------------------------- A: any Angel session, shared cache


def test_user_without_own_session_uses_another_connected_session(monkeypatch):
    from types import SimpleNamespace

    from app.broker import registry as broker_registry

    live = SimpleNamespace(_connected=True, _live_authenticated=True, _jwt_token="jwt")
    sandbox = SimpleNamespace(_connected=True, _live_authenticated=False, _jwt_token="ao_sim_x")
    own_reg = SimpleNamespace(get_adapter=lambda bt: sandbox)
    other_reg = SimpleNamespace(get_adapter=lambda bt: live)
    monkeypatch.setattr(broker_registry, "get_user_broker_registry", lambda uid, db=None: own_reg)
    monkeypatch.setattr(broker_registry, "_user_broker_registries", {"me": own_reg, "other": other_reg})
    assert official_candles._live_adapter("me") is live
    monkeypatch.setattr(broker_registry, "_user_broker_registries", {"me": own_reg})
    assert official_candles._live_adapter("me") is None


def test_one_angel_call_serves_every_user_on_the_same_strike(monkeypatch):
    from datetime import datetime, timezone

    official_candles.clear_gates()
    fake = FakeAngel()
    monkeypatch.setattr(official_candles, "_live_adapter", lambda uid: fake)
    bucket = datetime(2026, 12, 7, 3, 45, tzinfo=timezone.utc)  # 09:15 IST
    a = official_candles.official_candle_for("user-a", "990101", bucket)
    b = official_candles.official_candle_for("user-b", "990101", bucket)
    assert a is b and (a.high, a.low) == (Decimal("152.7"), Decimal("144.55"))
    assert len(fake.calls) == 1
    official_candles.clear_gates()


# ----------------------------------------------------------------- B: paper exit on the official candle


def _open_ce_position(user_id):
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    _feed(("150.00", "152.00", "145.00", "146.00"), T_C1, user_id)
    _feed(("144.00", "150.00", "143.00", "149.00"), T_C2, user_id)
    _tick(CE_TOK, "150.45", T_C3)
    _settle(user_id)
    eng = get_user_dual_strategy_engines(user_id)["CE"]
    assert eng.setup.state == ThreeCandleState.POSITION_OPEN
    return eng


def _wait_state(eng, state, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if eng.setup.state == state:
            return True
        time.sleep(0.02)
    return False


def test_target_spike_missed_by_ticks_exits_at_the_target(angel):
    user_id, factory, fake = angel
    eng = _open_ce_position(user_id)
    target = eng.setup.target_level  # from official C2: 150.40 + 0.8 * 7.45 = 156.36
    assert target == Decimal("156.36")
    # The ticks of the breakout candle never reach the target, but Angel One's candle did (156.40).
    fake.bars["2026-12-07 09:25"] = {"open": 149.00, "high": 156.40, "low": 148.50, "close": 153.00}
    _tick(CE_TOK, "153.10", T_C3 + timedelta(seconds=20))
    _tick(CE_TOK, "153.00", T_C3 + timedelta(minutes=5))  # closes the 09:25 bucket
    assert _wait_state(eng, ThreeCandleState.POSITION_CLOSED)
    from sqlalchemy import select

    from app.execution.models import PaperOrderRecord

    with factory() as s:
        s.info["user_id"] = user_id
        sell = s.scalar(select(PaperOrderRecord).where(PaperOrderRecord.side == "SELL"))
    assert sell.exit_reason == "TARGET" and Decimal(sell.average_fill_price) == Decimal("156.36")


def test_entry_candle_dip_below_sl_is_not_an_exit(angel):
    user_id, factory, fake = angel
    eng = _open_ce_position(user_id)
    # Low under the SL (142.45) in the SAME candle the position was bought: may be before the entry.
    fake.bars["2026-12-07 09:25"] = {"open": 149.00, "high": 152.00, "low": 142.00, "close": 151.00}
    _tick(CE_TOK, "151.00", T_C3 + timedelta(minutes=5))
    time.sleep(0.5)
    assert eng.setup.state == ThreeCandleState.POSITION_OPEN


def test_later_candle_breaking_sl_exits_at_the_sl(angel):
    user_id, factory, fake = angel
    eng = _open_ce_position(user_id)
    fake.bars["2026-12-07 09:25"] = {"open": 149.00, "high": 152.00, "low": 148.00, "close": 151.00}
    fake.bars["2026-12-07 09:30"] = {"open": 151.00, "high": 151.50, "low": 142.00, "close": 145.00}
    _tick(CE_TOK, "151.00", T_C3 + timedelta(minutes=5))
    _tick(CE_TOK, "145.00", T_C3 + timedelta(minutes=10))  # closes 09:30; ticks never went under the 142.45 SL
    assert _wait_state(eng, ThreeCandleState.POSITION_CLOSED)


@pytest.mark.parametrize("low,hit", [("89.55", None), ("89.50", "STOP_LOSS"), ("89.45", "STOP_LOSS")])
def test_paper_stop_loss_counts_as_soon_as_the_candle_touches_it(monkeypatch, low, hit):
    from app.execution import paper_bridge
    from app.market_data.official_candles import apply_candle_exit
    from app.strategy.three_candle_engine import CandleData, ThreeCandleState, ThreeCandleStrategyEngine

    sent = []
    monkeypatch.setattr(paper_bridge, "is_paper_trading_mode", lambda uid: True)
    monkeypatch.setattr(paper_bridge, "handle_strategy_signals", lambda *a, **k: sent.append(1))
    engine = ThreeCandleStrategyEngine(instrument_id="X")
    s = engine.setup
    s.state, s.has_active_position = ThreeCandleState.POSITION_OPEN, True
    s.stop_loss_level, s.target_level = Decimal("89.50"), Decimal("117")
    candle = CandleData(open=Decimal("95"), high=Decimal("96"), low=Decimal(low), close=Decimal("94"),
                        timestamp=datetime(2026, 12, 23, 5, 0, tzinfo=timezone.utc))
    assert apply_candle_exit("u", "CE", engine, s.setup_id, candle) == hit and len(sent) == (1 if hit else 0)


def test_no_market_buy_when_the_price_is_already_at_the_stop_loss():
    from app.execution.paper_bridge import _market_buy_wait_or_stop
    from app.strategy.three_candle_engine import ThreeCandleStrategyEngine

    s = ThreeCandleStrategyEngine(instrument_id="X").setup
    s.entry_trigger_level, s.stop_loss_level, s.target_level = Decimal("105"), Decimal("89.50"), Decimal("117")
    assert _market_buy_wait_or_stop(s, Decimal("89.55")) == (True, None)
    assert _market_buy_wait_or_stop(s, Decimal("89.50"))[0] is False
