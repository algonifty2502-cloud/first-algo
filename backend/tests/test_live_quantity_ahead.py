"""LIVE: near the target / stop loss the demat quantity is read ahead, so the SELL goes out at once.
Setup of these tests: bought 130 qty at 106.30, stop loss 89.50, target 117.00."""
from __future__ import annotations

import threading
import time
from decimal import Decimal

import pytest

from app import db as app_db
from app.execution import live_safety
from app.strategy.three_candle_engine import ThreeCandleState
from tests.test_live_execution import SYMBOL, live_user  # noqa: F401
from tests.test_live_market_orders import SELL, _market_style, bought, tick  # noqa: F401
from tests.test_live_safety import _fast, passes, wrap  # noqa: F401


@pytest.fixture
def held(live_user, monkeypatch):  # noqa: F811
    """An open position, past the first seconds after the BUY, and the list of requests from now on."""
    uid, eng, fake = live_user
    bought(uid, eng, fake)
    passes()
    monkeypatch.setattr(live_safety, "DEMAT_CHECK_SECONDS", 1e9)  # the slower check has its own tests
    monkeypatch.setattr("app.risk.guard.daily_pnl", lambda *a, **k: None)  # reads the same list
    fake._last_read.clear()
    calls: list[str] = []

    def hook(path, payload, real):
        calls.append(path.rsplit("/", 1)[1])
        return real()

    wrap(fake, hook)
    return uid, eng, fake, calls


def near(uid, eng, fake, price):
    """The price comes near a level and the background check runs once."""
    tick(uid, eng, fake, price)
    passes()
    read = live_safety._QUANTITY.get((uid, "CE"))
    if read is not None:
        assert read.done.wait(5)
    return read


def before_sell(calls):
    return calls[: calls.index("placeOrder")]


def sells(fake):
    return [p["quantity"] for p in fake.placed if p["transactiontype"] == SELL]


@pytest.mark.parametrize("close, hit", [("91", "89.40"), ("115", "117.10")])
def test_sell_goes_out_without_asking_first(held, close, hit):
    uid, eng, fake, calls = held
    assert near(uid, eng, fake, close).held == 130
    assert calls.count("getPosition") == 1
    calls.clear()
    tick(uid, eng, fake, hit)
    assert before_sell(calls) == []  # the SELL is the very first request
    assert sells(fake) == ["130"] and fake.net[SYMBOL] == 0
    assert eng.setup.state == ThreeCandleState.POSITION_CLOSED


def test_nothing_is_read_far_from_the_levels(held):
    uid, eng, fake, calls = held
    assert near(uid, eng, fake, "103") is None
    assert "getPosition" not in calls


def test_read_every_two_seconds_only(held):
    uid, eng, fake, calls = held
    read = near(uid, eng, fake, "91")
    passes(4)
    assert calls.count("getPosition") == 1
    read.asked_at -= live_safety.QUANTITY_EVERY_SECONDS
    passes()
    assert live_safety._QUANTITY[(uid, "CE")].done.wait(5) and calls.count("getPosition") == 2


def test_an_old_reading_is_not_used(held):
    uid, eng, fake, calls = held
    near(uid, eng, fake, "91").asked_at -= live_safety.QUANTITY_VALID_SECONDS + 0.1
    fake._last_read.clear()
    calls.clear()
    tick(uid, eng, fake, "89.40")
    assert before_sell(calls) == ["getPosition"] and sells(fake) == ["130"]


def test_a_sudden_jump_asks_first(held):
    uid, eng, fake, calls = held
    fake._last_read.clear()
    tick(uid, eng, fake, "85")
    assert before_sell(calls) == ["getPosition"] and sells(fake) == ["130"]


def test_part_sold_by_hand_is_asked_again_and_only_the_rest_is_sold(held):
    uid, eng, fake, calls = held
    fake.net[SYMBOL] = 65
    assert near(uid, eng, fake, "91").held == 65
    fake._last_read.clear()
    calls.clear()
    tick(uid, eng, fake, "89.40")
    assert before_sell(calls) == ["getPosition"] and sells(fake) == ["65"] and fake.net[SYMBOL] == 0


def test_closed_by_hand_is_never_sold(held, monkeypatch):
    uid, eng, fake, _calls = held
    monkeypatch.setattr(live_safety, "YOUNG_FILL_SECONDS", 0.0)
    fake.net[SYMBOL] = 0
    assert near(uid, eng, fake, "91").held == 0
    fake._last_read.clear()
    tick(uid, eng, fake, "89.40")
    assert sells(fake) == [] and not eng.setup.has_active_position


def test_unreadable_demat_is_asked_again(held, monkeypatch):
    uid, eng, fake, calls = held
    monkeypatch.setattr(fake, "fetch_net_quantity", lambda *a, **k: None)
    assert near(uid, eng, fake, "91").held is None
    assert live_safety.ready_quantity(uid, "CE", eng.setup, 130) is None


def test_reading_on_its_way_is_waited_for_not_repeated(held):
    uid, eng, fake, calls = held
    go = threading.Event()

    def slow(path, payload, real):
        if path.endswith("/getPosition"):
            go.wait(5)
        return real()

    wrap(fake, slow)
    tick(uid, eng, fake, "91")
    passes()
    threading.Timer(0.2, go.set).start()
    started = time.monotonic()
    tick(uid, eng, fake, "89.40")
    assert calls.count("getPosition") == 1 and sells(fake) == ["130"]
    assert time.monotonic() - started < 1.0  # a second request would have waited for its turn


def test_a_reply_of_the_last_second_beats_a_reading_on_its_way(held, monkeypatch):
    uid, eng, fake, calls = held
    monkeypatch.setattr(fake, "_READ_GAP_SECONDS", 1.05)  # as in real life; the other tests do not wait
    fake.fetch_positions()  # another reader (daily loss check, the page) just got it
    read = live_safety.QuantityRead(eng.setup.setup_id, SYMBOL, time.monotonic(), threading.Event())
    live_safety._QUANTITY[(uid, "CE")] = read  # still waiting for its turn
    calls.clear()
    started = time.monotonic()
    tick(uid, eng, fake, "89.40")
    assert before_sell(calls) == [] and sells(fake) == ["130"] and time.monotonic() - started < 0.8


def test_refused_sell_is_repeated_with_a_new_reading(held, monkeypatch):
    uid, eng, fake, calls = held
    near(uid, eng, fake, "91")
    live_safety.note_sell(eng.setup, "rejected")
    assert live_safety.ready_quantity(uid, "CE", eng.setup, 130) is None
    live_safety.note_sell(eng.setup, "unknown")
    assert live_safety.ready_quantity(uid, "CE", eng.setup, 130) is None


def test_a_reading_is_used_once_and_only_for_its_own_position(held):
    uid, eng, fake, _calls = held
    read = near(uid, eng, fake, "91")
    assert live_safety.ready_quantity(uid, "CE", eng.setup, 130) == 130
    assert live_safety.ready_quantity(uid, "CE", eng.setup, 130) is None
    read.setup_id = "another-setup"
    live_safety._QUANTITY[(uid, "CE")] = read
    assert live_safety.ready_quantity(uid, "CE", eng.setup, 130) is None


def test_other_exits_still_ask_first(held):
    from app.risk.square_off import EMERGENCY_STOP, square_off_all_and_stop_algo

    uid, eng, fake, calls = held
    near(uid, eng, fake, "91")
    fake._last_read.clear()
    calls.clear()
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        square_off_all_and_stop_algo(s, uid, EMERGENCY_STOP)
    assert "getPosition" in before_sell(calls) and sells(fake) == ["130"]


def test_limit_style_with_a_waiting_target_is_unchanged(held, monkeypatch):
    from app.execution import live_resting

    uid, eng, fake, calls = held
    live_resting.place_target(uid, "CE", eng.setup, SYMBOL, 130)
    if live_resting.get(uid, "CE", "TARGET") is None:
        live_resting._put(live_resting.RestingOrder("TARGET", uid, "CE", eng.setup.setup_id, SYMBOL, "X1",
                                                    Decimal("117"), 130, "NORMAL", time.monotonic()))
    eng.setup.last_tick_price = Decimal("91")
    live_safety.read_quantity_ahead(uid, "CE", eng, fake)
    assert (uid, "CE") not in live_safety._QUANTITY
