"""CE / PE legs use Angel One's own 5-minute OHLC, not the tick-built candle."""
from __future__ import annotations

import time
from datetime import timedelta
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
    assert s.stop_loss_level == Decimal("142.95")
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
    calls = len(fake.calls)
    # Next bucket closes with the position open: SL acts on that very tick, no fetch, no hold.
    _tick(CE_TOK, "142.00", T_C3 + timedelta(minutes=5))
    assert official_candles.leg_gate(user_id, "CE").pending is False
    assert len(fake.calls) == calls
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
