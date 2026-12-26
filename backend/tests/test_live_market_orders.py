"""LIVE order style MARKET (the default): BUY, target and stop loss are all market orders, sent by the
tick that crosses the level. Setup of these tests: C2 high 105, stop loss 89.50, target 117.00, 130 qty."""
from __future__ import annotations

import time
import urllib.error
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app import db as app_db
from app.broker.angel_one import AngelOneAdapter
from app.core.config import Settings, get_settings
from app.execution import live_resting, live_safety, paper_bridge
from app.execution.paper_bridge import handle_strategy_signals
from app.market_data.angel_one_feed import angel_one_feed
from app.strategy import user_strategy_registry as usr
from app.strategy.three_candle_engine import CandleData, ThreeCandleState
from tests.test_live_execution import SYMBOL, TOKEN, _confirmations_done, _tick, live_user  # noqa: F401
from tests.test_live_safety import (  # noqa: F401
    RATE_LIMITED, _fast, algo_position, live_client, margin_check, passes, restart, wrap,
)

BUY, SELL = "BUY", "SELL"


@pytest.fixture(autouse=True)
def _market_style(live_user, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "live_order_type", "MARKET")
    yield
    angel_one_feed.last_ltp.pop(TOKEN, None)
    angel_one_feed.last_tick_at_by_token.pop(TOKEN, None)


def setup_waiting(eng, minutes_ago=0):
    """C1 and C2 are complete; Candle 3 started a few seconds ago."""
    c3 = datetime.now(timezone.utc) - timedelta(seconds=2, minutes=minutes_ago)
    d = Decimal
    eng.process_candle(CandleData(open=d("110"), high=d("112"), low=d("95"), close=d("100"), timestamp=c3 - timedelta(minutes=10)))
    eng.process_candle(CandleData(open=d("92"), high=d("105"), low=d("90"), close=d("104"), timestamp=c3 - timedelta(minutes=5)))
    assert eng.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert (eng.setup.entry_trigger_level, eng.setup.stop_loss_level, eng.setup.target_level) == (d("105"), d("89.50"), d("117.00"))
    return c3


def tick(uid, eng, fake, price, fill=None):
    """The market trades at `price`; a market order of that moment fills at `fill` (default: price)."""
    now = datetime.now(timezone.utc)
    fake.fill_price = Decimal(str(fill if fill is not None else price))
    fake.trade(price)
    eng.process_tick(Decimal(str(price)), now)
    handle_strategy_signals(eng, _tick(str(price), now), user_id=uid, side="CE", lots=2)
    _confirmations_done(10)


def orders(fake):
    return [(p["transactiontype"], p["ordertype"]) for p in fake.placed]


def bought(uid, eng, fake, price="106.30"):
    setup_waiting(eng)
    tick(uid, eng, fake, price)
    assert algo_position(eng) and fake.net[SYMBOL] == 130


def test_market_is_the_default_style():
    assert Settings.model_fields["live_order_type"].default == "MARKET"


# ------------------------------------------------------------------ normal trades


def test_breakout_buys_at_market_even_when_nobody_sells_at_c2_high(live_user):
    uid, eng, fake = live_user
    setup_waiting(eng)
    tick(uid, eng, fake, "104.90")
    passes(3)
    assert fake.placed == []  # nothing waits at the exchange
    tick(uid, eng, fake, "105")
    assert fake.placed == []  # exactly C2 high is not a breakout
    tick(uid, eng, fake, "106.30", fill="106.45")  # jumped over 105: a limit at 105 would have missed it
    assert orders(fake) == [(BUY, "MARKET")]
    b = fake.placed[0]
    assert (b["price"], b["triggerprice"], b["variety"], b["quantity"], b["producttype"]) == ("0", "0", "NORMAL", "130", "INTRADAY")
    assert algo_position(eng) and eng.setup.option_entry_avg_price == Decimal("106.45")  # the real fill price
    assert (eng.setup.stop_loss_level, eng.setup.target_level) == (Decimal("89.50"), Decimal("117.00"))
    passes(3)
    assert len(fake.placed) == 1  # no target order rests either


def test_target_sells_at_market(live_user):
    uid, eng, fake = live_user
    bought(uid, eng, fake)
    tick(uid, eng, fake, "116.95")
    assert len(fake.placed) == 1
    tick(uid, eng, fake, "117", fill="116.90")
    assert orders(fake) == [(BUY, "MARKET"), (SELL, "MARKET")] and fake.placed[1]["quantity"] == "130"
    assert fake.net[SYMBOL] == 0 and eng.setup.state == ThreeCandleState.POSITION_CLOSED
    assert eng.setup.option_exit_avg_price == Decimal("116.9") and fake.cancelled == []


def test_stop_loss_sells_at_market_with_a_single_order(live_user):
    uid, eng, fake = live_user
    bought(uid, eng, fake)
    tick(uid, eng, fake, "89.55")
    assert len(fake.placed) == 1  # one step above the level: nothing yet
    tick(uid, eng, fake, "89.50", fill="89.30")  # touching the level is enough
    assert orders(fake) == [(BUY, "MARKET"), (SELL, "MARKET")]
    assert fake.net[SYMBOL] == 0 and fake.cancelled == [] and eng.setup.state == ThreeCandleState.POSITION_CLOSED


def test_history_names_the_exit_reason(live_user):
    from app.live_account import history

    uid, eng, fake = live_user
    history.reset()
    bought(uid, eng, fake)
    tick(uid, eng, fake, "118")
    rows = [{**o, "updatetime": "08-Dec-2026 10:00:00", "exit_reason": history._EXIT_REASON.get(o["orderid"])}
            for o in fake.orders.values()]
    assert [t["exit_reason"] for t in history.trades_from_orders(rows)] == ["TARGET"]


# ------------------------------------------------------------------ speed


def test_buy_does_not_wait_for_the_risk_check(live_user, monkeypatch):
    uid, eng, fake = live_user
    setup_waiting(eng)
    checks = []

    def slow_check(*_a, **_k):
        checks.append(1)
        time.sleep(0.5)

    monkeypatch.setattr("app.risk.guard.new_entry_block_reason", slow_check)
    passes()  # armed while waiting
    assert checks == [1]
    sent = {}
    wrap(fake, lambda path, payload, real: (sent.setdefault("at", time.monotonic()) if path.endswith("placeOrder") else None, real())[1])
    started = time.monotonic()
    tick(uid, eng, fake, "106")
    assert sent["at"] - started < 0.25 and checks == [1] and algo_position(eng)


def test_block_found_while_waiting_stops_the_buy(live_user, monkeypatch):
    uid, eng, fake = live_user
    setup_waiting(eng)
    monkeypatch.setattr("app.risk.guard.new_entry_block_reason", lambda *a, **k: "Daily max loss ₹5000 reached: no new entries")
    passes()
    tick(uid, eng, fake, "106")
    assert fake.placed == [] and "Daily max loss" in eng.setup.status_message


def test_an_old_check_is_made_again(live_user, monkeypatch):
    uid, eng, fake = live_user
    setup_waiting(eng)
    passes()
    monkeypatch.setattr(live_resting, "ARM_VALID_SECONDS", -1.0)
    monkeypatch.setattr("app.risk.guard.new_entry_block_reason", lambda *a, **k: "Emergency stop is active")
    tick(uid, eng, fake, "106")
    assert fake.placed == []


# ------------------------------------------------------------------ order not filled


def _stuck_buys(fake, times):
    """Angel One's price protection: the market order stays open, nobody sells inside its band."""
    left = {"n": times}

    def hook(path, payload, real):
        res = real()
        if path.endswith("/placeOrder") and payload["transactiontype"] == BUY and left["n"]:
            left["n"] -= 1
            row = fake.orders[res["data"]["orderid"]]
            fake.net[SYMBOL] -= int(row["quantity"])
            row.update(orderstatus="open", filledshares="0", averageprice=0, price="1.00")
        return res

    wrap(fake, hook)


def test_unfilled_market_buy_is_cancelled_and_sent_again_above_c2_high_only(live_user):
    uid, eng, fake = live_user
    _stuck_buys(fake, 1)
    setup_waiting(eng)
    tick(uid, eng, fake, "106")
    assert fake.orders["ORD1"]["orderstatus"] == "cancelled" and eng.setup.state == ThreeCandleState.ENTRY_TRIGGERED
    tick(uid, eng, fake, "104.50")  # the breakout is gone for the moment
    assert len(fake.placed) == 1
    tick(uid, eng, fake, "107")
    assert len(fake.placed) == 2 and algo_position(eng) and fake.net[SYMBOL] == 130  # one position, not two


def test_buy_is_tried_three_times_at_most(live_user):
    uid, eng, fake = live_user
    _stuck_buys(fake, 99)
    setup_waiting(eng)
    for p in ("106", "106.5", "107", "107.5", "108"):
        tick(uid, eng, fake, p)
    assert len(fake.placed) == 3 and eng.setup.state == ThreeCandleState.INVALIDATED and fake.net[SYMBOL] == 0


def test_no_repeat_after_candle_3_or_while_paused(live_user):
    uid, eng, fake = live_user
    _stuck_buys(fake, 99)
    setup_waiting(eng)
    tick(uid, eng, fake, "106")
    eng.setup.data_feed_valid = False  # Pause
    tick(uid, eng, fake, "107")
    assert len(fake.placed) == 1
    from app.execution.live_state import buy_in_flight
    assert not buy_in_flight(eng.setup)  # a paused leg can change its strike
    eng.setup.data_feed_valid = True
    eng.setup.c3_timestamp -= timedelta(minutes=5)
    tick(uid, eng, fake, "108")
    assert len(fake.placed) == 1 and eng.setup.state == ThreeCandleState.INVALIDATED


def test_refused_buy_is_not_repeated(live_user):
    uid, eng, fake = live_user
    setup_waiting(eng)
    fake.outcomes = ["rejected"]
    tick(uid, eng, fake, "106")
    tick(uid, eng, fake, "107")
    assert len(fake.placed) == 1 and eng.setup.state == ThreeCandleState.INVALIDATED and "Margin" in eng.setup.status_message


def test_buy_is_not_repeated_while_its_cancel_is_unknown(live_user):
    uid, eng, fake = live_user
    _stuck_buys(fake, 1)
    wrap(fake, lambda path, payload, real: (_ for _ in ()).throw(RATE_LIMITED()) if path.endswith("/cancelOrder") else real())
    setup_waiting(eng)
    tick(uid, eng, fake, "106")
    tick(uid, eng, fake, "107")
    assert len(fake.placed) == 1 and live_resting.is_tracked("ORD1")  # a second BUY could mean two positions


def test_part_filled_buy_keeps_and_protects_the_part(live_user):
    uid, eng, fake = live_user
    setup_waiting(eng)

    def hook(path, payload, real):
        res = real()
        if path.endswith("/placeOrder") and payload["transactiontype"] == BUY:
            fake.orders[res["data"]["orderid"]].update(orderstatus="open", filledshares="65", price="1.00")
            fake.net[SYMBOL] = 65
        return res

    wrap(fake, hook)
    tick(uid, eng, fake, "106")
    assert algo_position(eng) and eng.setup.entry_quantity == 65 and fake.orders["ORD1"]["orderstatus"] == "cancelled"
    tick(uid, eng, fake, "89")
    assert fake.placed[-1]["quantity"] == "65" and fake.net[SYMBOL] == 0


def test_unfilled_market_sell_is_sent_again(live_user):
    uid, eng, fake = live_user
    bought(uid, eng, fake)
    stuck = {"n": 1}

    def hook(path, payload, real):
        res = real()
        if path.endswith("/placeOrder") and stuck["n"]:
            stuck["n"] = 0
            row = fake.orders[res["data"]["orderid"]]
            fake.net[SYMBOL] += int(row["quantity"])
            row.update(orderstatus="open", filledshares="0", averageprice=0, price="999")
        return res

    wrap(fake, hook)
    tick(uid, eng, fake, "89")
    assert fake.orders["ORD2"]["orderstatus"] == "cancelled" and eng.setup.has_active_position
    tick(uid, eng, fake, "88")
    assert fake.net[SYMBOL] == 0 and len(fake.placed) == 3


# ------------------------------------------------------------------ price already past the levels


@pytest.mark.parametrize("now,reason", [("88", "reached the stop loss"), ("89.50", "reached the stop loss"), ("117", "reached the target")])
def test_no_buy_that_would_be_sold_on_the_next_tick(live_user, now, reason):
    """Ticks held for the official candle are replayed late: the newest price decides."""
    uid, eng, fake = live_user
    setup_waiting(eng)
    angel_one_feed.last_ltp[TOKEN] = Decimal(now)
    angel_one_feed.last_tick_at_by_token[TOKEN] = datetime.now(timezone.utc)
    tick(uid, eng, fake, "106")
    assert fake.placed == [] and eng.setup.state == ThreeCandleState.INVALIDATED and reason in eng.setup.status_message


# ------------------------------------------------------------------ restart, lost answers, demat


def test_restart_with_an_open_position_and_an_old_target_order(live_user):
    """A position opened in the LIMIT style before this version: its old target order must not stay."""
    uid, eng, fake = live_user
    bought(uid, eng, fake)
    fake.orders["OLDT"] = {
        "orderid": "OLDT", "tradingsymbol": SYMBOL, "transactiontype": SELL, "ordertype": "LIMIT", "variety": "NORMAL",
        "ordertag": f"ALGOTCE{eng.setup.setup_id[:8]}", "price": "117.00", "triggerprice": "0", "quantity": "130",
        "filledshares": "0", "averageprice": 0, "orderstatus": "open", "text": ""}
    margin_check(fake)
    eng2 = restart(uid)
    passes(2)
    assert fake.orders["OLDT"]["orderstatus"] == "cancelled" and len(fake.placed) == 1
    assert eng2.setup.entry_quantity == 130
    tick(uid, eng2, fake, "117.20")
    assert fake.net[SYMBOL] == 0 and len(fake.placed) == 2


def test_stop_loss_right_after_a_restart(live_user):
    uid, eng, fake = live_user
    bought(uid, eng, fake)
    eng2 = restart(uid)
    tick(uid, eng2, fake, "88")
    assert fake.net[SYMBOL] == 0 and len(fake.placed) == 2


def test_lost_buy_answer_is_found_and_protected(live_user, monkeypatch):
    uid, eng, fake = live_user
    monkeypatch.setattr(AngelOneAdapter, "_PLACE_LOOKUP_DELAY_SECONDS", 0.0)
    down = {"on": True}

    def hook(path, payload, real):
        if path.endswith("/placeOrder") and down["on"]:
            real()
            raise TimeoutError("The read operation timed out")
        if path.endswith("/getOrderBook") and down["on"]:
            raise RATE_LIMITED()
        return real()

    wrap(fake, hook)
    setup_waiting(eng)
    tick(uid, eng, fake, "106")
    assert fake.net[SYMBOL] == 130 and not eng.setup.has_active_position
    tick(uid, eng, fake, "107")
    assert len(fake.placed) == 1  # never bought twice
    down["on"] = False
    passes(2)
    assert algo_position(eng) and len(fake.placed) == 1
    tick(uid, eng, fake, "88")
    assert fake.net[SYMBOL] == 0


def test_unreadable_broker_never_sells_twice(live_user):
    uid, eng, fake = live_user
    bought(uid, eng, fake)
    state = {"down": False}

    def hook(path, payload, real):
        if state["down"] and path.endswith(("/getOrderBook", "/getPosition")):
            raise urllib.error.HTTPError("u", 403, "rate", {}, None)
        res = real()
        if path.endswith("/placeOrder"):
            state["down"] = True
        return res

    wrap(fake, hook)
    now = datetime.now(timezone.utc)
    fake.fill_price = Decimal("88")
    eng.process_tick(Decimal("88"), now)
    for p in ("88", "87", "86"):
        handle_strategy_signals(eng, _tick(p, now), user_id=uid, side="CE", lots=2)
        time.sleep(0.2)
    assert len(fake.placed) == 2
    state["down"] = False
    _confirmations_done(10)
    assert fake.net[SYMBOL] == 0 and len(fake.placed) == 2 and eng.setup.state == ThreeCandleState.POSITION_CLOSED


def test_position_closed_by_hand_is_not_sold_again(live_user, monkeypatch):
    monkeypatch.setattr(live_safety, "YOUNG_FILL_SECONDS", 0.0)
    uid, eng, fake = live_user
    bought(uid, eng, fake)
    fake.net[SYMBOL] = 0
    passes(3)
    assert not eng.setup.has_active_position
    tick(uid, eng, fake, "88")
    assert len(fake.placed) == 1


def test_emergency_stop_sells_at_market(live_user):
    from app.risk.square_off import EMERGENCY_STOP, square_off_all_and_stop_algo

    uid, eng, fake = live_user
    bought(uid, eng, fake)
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        report = square_off_all_and_stop_algo(s, uid, EMERGENCY_STOP)
    assert fake.net[SYMBOL] == 0 and orders(fake) == [(BUY, "MARKET"), (SELL, "MARKET")] and not report.failed


def test_two_quick_ticks_buy_once(live_user):
    uid, eng, fake = live_user
    setup_waiting(eng)
    now = datetime.now(timezone.utc)
    fake.fill_price = Decimal("106")
    eng.process_tick(Decimal("106"), now)
    for p in ("106", "106.1", "106.2"):
        handle_strategy_signals(eng, _tick(p, now), user_id=uid, side="CE", lots=2)
    _confirmations_done()
    assert len(fake.placed) == 1 and fake.net[SYMBOL] == 130


def test_paper_mode_sends_nothing_to_the_broker(live_user):
    from app.broker.registry import get_user_broker_registry

    uid, eng, fake = live_user
    get_user_broker_registry(uid)._live_trading_enabled = False
    setup_waiting(eng)
    passes()
    tick(uid, eng, fake, "106")
    assert fake.placed == [] and usr is not None
