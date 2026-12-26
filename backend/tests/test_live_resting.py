"""LIVE exact-price orders: stop-limit BUY resting at C2 high, LIMIT SELL resting at the target."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.execution import live_resting, paper_bridge
from app.execution.paper_bridge import handle_strategy_signals
from app.strategy.three_candle_engine import CandleData, ThreeCandleState
from tests.test_live_execution import SYMBOL, _tick, _wait_for, live_user  # noqa: F401


def _valid_setup(eng):
    """C1 red (H 112 / L 95), C2 green (H 105 / L 90): waiting for a C3 break of 105."""
    t0 = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10)
    eng.process_candle(CandleData(open=Decimal("110"), high=Decimal("112"), low=Decimal("95"), close=Decimal("100"), timestamp=t0))
    eng.process_candle(CandleData(open=Decimal("92"), high=Decimal("105"), low=Decimal("90"), close=Decimal("104"),
                                  timestamp=t0 + timedelta(minutes=5)))
    assert eng.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    return t0 + timedelta(minutes=10, seconds=5)


def test_tick_rounding():
    assert live_resting.tick_up(Decimal("80.23")) == Decimal("80.25")
    assert live_resting.tick_up(Decimal("80.25")) == Decimal("80.25")
    assert live_resting.tick_down(Decimal("76.37")) == Decimal("76.35")


def test_valid_setup_rests_a_stop_limit_buy_at_c2_high_and_it_takes_the_breakout(live_user):
    uid, eng, fake = live_user
    ts = _valid_setup(eng)
    fake.trade("104.00")
    live_resting.reconcile_once()

    buy = fake.placed[0]
    assert buy["variety"] == "STOPLOSS" and buy["ordertype"] == "STOPLOSS_LIMIT"
    assert Decimal(buy["triggerprice"]) == Decimal("105") and Decimal(buy["price"]) == Decimal("105")
    assert buy["ordertag"].startswith("ALGOECE") and buy["quantity"] == "130"
    live_resting.reconcile_once()
    assert len(fake.placed) == 1  # not placed twice

    fake.trade("105.00")  # exchange triggers and fills at exactly 105.00
    eng.process_tick(Decimal("105.50"), ts)
    assert eng.setup.state == ThreeCandleState.ENTRY_TRIGGERED
    handle_strategy_signals(eng, _tick("105.50", ts), user_id=uid, side="CE", lots=2)

    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)
    assert eng.setup.option_entry_avg_price == Decimal("105")
    buys = [p for p in fake.placed if p["transactiontype"] == "BUY"]
    assert len(buys) == 1  # the resting order was the entry; no second BUY
    assert _wait_for(lambda: len(fake.placed) == 2)
    tgt = fake.placed[1]
    assert tgt["ordertype"] == "LIMIT" and tgt["transactiontype"] == "SELL" and Decimal(tgt["price"]) == Decimal("117")
    assert tgt["ordertag"].startswith("ALGOTCE")


def test_gap_above_c2_high_never_buys_higher(live_user, monkeypatch):
    monkeypatch.setattr(paper_bridge, "_LIVE_CONFIRM_TIMEOUT_SECONDS", 0.6)
    uid, eng, fake = live_user
    ts = _valid_setup(eng)
    fake.trade("104.00")
    live_resting.reconcile_once()

    fake.trade("106.20")  # jumps past 105: stop triggers, but the 105 limit is not reachable
    eng.process_tick(Decimal("106.20"), ts)
    handle_strategy_signals(eng, _tick("106.20", ts), user_id=uid, side="CE", lots=2)

    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.INVALIDATED)
    assert not eng.setup.has_active_position
    assert ("ORD1", "STOPLOSS") in fake.cancelled
    assert fake.net.get(SYMBOL, 0) == 0
    assert "never bought above the trigger price" in (eng.setup.invalidation_reason or "")


def test_pause_cancels_the_resting_buy(live_user):
    uid, eng, fake = live_user
    _valid_setup(eng)
    fake.trade("104.00")
    live_resting.reconcile_once()
    assert len(fake.placed) == 1

    eng.setup.data_feed_valid = False  # Pause / Emergency / square-off stop the algo
    live_resting.reconcile_once()
    assert ("ORD1", "STOPLOSS") in fake.cancelled
    assert fake.orders["ORD1"]["orderstatus"] == "cancelled"
    assert live_resting.get(uid, "CE", "ENTRY") is None


def test_expired_setup_cancels_the_resting_buy(live_user):
    uid, eng, fake = live_user
    _valid_setup(eng)
    fake.trade("104.00")
    live_resting.reconcile_once()
    eng.setup.state = ThreeCandleState.EXPIRED  # Candle 3 ended without a breakout
    live_resting.reconcile_once()
    assert ("ORD1", "STOPLOSS") in fake.cancelled


def test_rejected_stop_order_falls_back_to_limit_at_c2_high(live_user, monkeypatch):
    monkeypatch.setattr(live_resting, "STATUS_CHECK_DELAY_SECONDS", 0.0)
    uid, eng, fake = live_user
    ts = _valid_setup(eng)
    fake.outcomes = ["rejected"]  # e.g. exchange refuses a trigger below the last price
    live_resting.reconcile_once()
    live_resting.reconcile_once()  # status check marks it failed; no re-placement loop
    assert len(fake.placed) == 1

    fake.trade("105.00")
    eng.process_tick(Decimal("105.50"), ts)
    handle_strategy_signals(eng, _tick("105.50", ts), user_id=uid, side="CE", lots=2)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)
    fallback = fake.placed[1]
    assert fallback["ordertype"] == "LIMIT" and Decimal(fallback["price"]) == Decimal("105")
    assert eng.setup.option_entry_avg_price == Decimal("105")


def test_left_over_entry_order_after_restart_is_cancelled(live_user):
    uid, eng, fake = live_user
    fake.orders["OLD1"] = {
        "orderid": "OLD1", "tradingsymbol": SYMBOL, "transactiontype": "BUY", "ordertype": "STOPLOSS_LIMIT",
        "variety": "STOPLOSS", "ordertag": "ALGOECEdeadbeef", "price": "99.00", "triggerprice": "99.00",
        "quantity": "130", "filledshares": "0", "averageprice": 0, "orderstatus": "trigger pending", "text": "",
    }
    live_resting.reconcile_once()
    assert ("OLD1", "STOPLOSS") in fake.cancelled
    assert fake.orders["OLD1"]["orderstatus"] == "cancelled"


def test_paper_mode_never_places_resting_orders(live_user):
    from app.broker.registry import get_user_broker_registry

    uid, eng, fake = live_user
    get_user_broker_registry(uid)._live_trading_enabled = False
    _valid_setup(eng)
    live_resting.reconcile_once()
    assert fake.placed == []
