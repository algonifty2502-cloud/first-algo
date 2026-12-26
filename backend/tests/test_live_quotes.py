"""LIVE stop loss and target from the waiting buyers / sellers (Snap Quote) and the once-a-second price."""
from __future__ import annotations

import asyncio
import json
import struct
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.execution import live_safety
from app.market_data.angel_one_feed import MODE_FULL, MODE_LTP, AngelOneFeed, angel_one_feed
from app.strategy.three_candle_engine import ThreeCandleState
from tests.test_live_execution import SYMBOL, _wait_for, live_user  # noqa: F401
from tests.test_live_market_orders import _market_style, bought  # noqa: F401
from tests.test_live_safety import TOKEN, _fast, market_sells  # noqa: F401

D = Decimal
WATCH = live_safety.watch_quotes  # the real one; the fixtures switch it off
IST = ZoneInfo("Asia/Kolkata")


def book(bid, ask, bid_qty=1000, ask_qty=1000):
    return [(D(bid), bid_qty)], [(D(ask), ask_qty)]


def packet(token="43210", ltp=5265, buyers=((5260, 650), (5255, 1300)), sellers=((5270, 65), (5275, 1300)), mode=3):
    """A Snap Quote packet as Angel One's own SDK reads it."""
    raw = struct.pack("<BB25sqqq", mode, 2, token.encode(), 7, int(time.time() * 1000), ltp)
    raw += b"\x01" * (147 - len(raw))
    rows = [(1, q, p) for p, q in buyers] + [(1, 0, 0)] * (5 - len(buyers))
    rows += [(0, q, p) for p, q in sellers] + [(0, 0, 0)] * (5 - len(sellers))
    raw += b"".join(struct.pack("<HqqH", f, q, p, 3) for f, q, p in rows)
    return raw + b"\x00" * 32


# ------------------------------------------------------------------ Snap Quote


def test_snap_quote_packet_gives_price_buyers_and_sellers():
    raw = packet()
    assert len(raw) == 379
    feed, got = AngelOneFeed(), []
    feed.add_tick_callback(got.append)
    feed._handle_raw_message(raw)
    t = got[0]
    assert (t.token, t.exchange_type, t.last_traded_price) == ("43210", 2, D("52.65"))
    assert t.book == ([(D("52.6"), 650), (D("52.55"), 1300)], [(D("52.7"), 65), (D("52.75"), 1300)])
    assert t.best_bid is None and t.best_ask is None  # they decide PAPER fills, which stay as they were


def test_ltp_packet_and_senseless_book_give_the_price_only():
    feed, got = AngelOneFeed(), []
    feed.add_tick_callback(got.append)
    feed._handle_raw_message(packet(mode=1)[:51])
    feed._handle_raw_message(packet(buyers=((5300, 65),), sellers=((5270, 65),)))  # buyer above the seller
    assert [(t.last_traded_price, t.book) for t in got] == [(D("52.65"), None)] * 2


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, msg):
        p = json.loads(msg)["params"]
        self.sent += [(p["mode"], e["exchangeType"], t) for e in p["tokenList"] for t in e["tokens"]]


def _sent(feed, monkeypatch=None):
    ws = FakeWS()
    asyncio.run(feed._send_subscribe(feed._subscriptions, ws))
    return sorted(ws.sent)


def test_options_are_subscribed_with_buyers_and_sellers_the_index_without(monkeypatch):
    feed = AngelOneFeed()
    feed.subscribe("26000", exchange_type=1)
    feed.subscribe("43210", exchange_type=2)
    feed.subscribe("43211", exchange_type=2)
    assert _sent(feed) == [(MODE_LTP, 1, "26000"), (MODE_FULL, 2, "43210"), (MODE_FULL, 2, "43211")]
    feed.resubscribe("43210", exchange_type=2)  # stayed silent: back to the plain mode
    assert _sent(feed) == [(MODE_LTP, 1, "26000"), (MODE_LTP, 2, "43210"), (MODE_FULL, 2, "43211")]
    monkeypatch.setattr("app.core.config.get_settings", lambda: SimpleNamespace(option_feed_mode="ltp"))
    assert {m for m, *_ in _sent(feed)} == {MODE_LTP}


# ------------------------------------------------------------------ stop loss / target from the book


@pytest.fixture
def held(live_user, monkeypatch):  # noqa: F811
    uid, eng, fake = live_user
    bought(uid, eng, fake)
    s = eng.setup
    assert s.state == ThreeCandleState.POSITION_OPEN and s.entry_quantity == 130
    noted = []
    monkeypatch.setattr(live_safety, "_note_quote_exit", lambda u, st, what: noted.append(what))
    return uid, eng, fake, s.stop_loss_level, s.target_level, noted


def test_only_a_reached_level_changes_the_price(held):
    uid, eng, _fake, sl, tgt, noted = held
    mid = (sl + tgt) / 2

    def price(ltp, b):
        return live_safety.exit_price(uid, "CE", eng.setup, ltp, b)

    assert price(mid, book(tgt, tgt + 1)) == tgt                       # buyers pay the target
    assert price(mid, book(sl - 2, sl - 1)) == sl - 1                  # everyone sells below the stop
    assert price(mid, book(sl - 1, sl)) == sl                          # everyone sells at the stop itself
    assert len(noted) == 3
    assert price(mid, book(sl - 1, tgt + 1)) == mid                    # a wide market alone says nothing
    assert price(mid, book(tgt - D("0.05"), tgt)) == mid
    assert price(mid, book(sl - 1, sl + D("0.05"))) == mid             # one step above the stop
    assert price(mid, book(sl - 1, sl, ask_qty=129)) == mid            # at the stop, but not the whole quantity
    assert price(mid, book(tgt, tgt + 1, bid_qty=65)) == mid           # buyers for half the quantity
    assert price(mid, book(sl - 2, sl - 1, ask_qty=129)) == mid
    assert price(tgt, book(sl - 2, sl - 1)) == tgt                     # a trade at a level always counts
    assert price(sl - 1, book(tgt, tgt + 1)) == sl - 1
    assert price(mid, None) == price(mid, ([], [])) == mid
    assert price(sl, book(tgt, tgt + 1)) == sl
    assert len(noted) == 3


def test_a_target_already_at_the_exchange_is_left_to_the_exchange(held, monkeypatch):
    from app.execution import live_resting

    uid, eng, _fake, sl, tgt, _noted = held
    mid = (sl + tgt) / 2
    monkeypatch.setattr(live_resting, "get", lambda u, leg, kind: object() if kind == "TARGET" else None)
    assert live_safety.exit_price(uid, "CE", eng.setup, mid, book(tgt, tgt + 1)) == mid
    assert live_safety.exit_price(uid, "CE", eng.setup, mid, book(sl - 2, sl - 1)) == sl - 1


def test_paper_and_waiting_setups_never_use_the_book(held, monkeypatch):
    uid, eng, _fake, sl, tgt, _noted = held
    mid, hit = (sl + tgt) / 2, book(tgt, tgt + 1)
    s = eng.setup
    real, s.order_id = s.order_id, "PAPER-ORD-1"
    assert live_safety.exit_price(uid, "CE", s, mid, hit) == mid
    s.order_id = real
    with monkeypatch.context() as m:
        m.setattr("app.execution.live_state.is_live_now", lambda u: False)
        assert live_safety.exit_price(uid, "CE", s, mid, hit) == mid
    s.state = ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert live_safety.exit_price(uid, "CE", s, mid, hit) == mid
    s.state = ThreeCandleState.POSITION_OPEN
    assert live_safety.exit_price(uid, "CE", s, mid, hit) == tgt


# ------------------------------------------------------------------ the price asked once a second


@pytest.fixture
def quotes(held, monkeypatch):
    uid, eng, fake, sl, tgt, noted = held
    reply = {"ltp": (sl + tgt) / 2, "age": 0, "buy": [], "sell": [], "down": False}
    asked = []

    def fetch(mode="LTP", exchange="NSE", token=""):
        asked.append((mode, exchange, token))
        if reply["down"]:
            raise TimeoutError("proxy slow")
        at = datetime.now(IST) + timedelta(seconds=1) - timedelta(seconds=reply["age"])
        return {"status": True, "data": {"fetched": [{
            "ltp": float(reply["ltp"]), "exchFeedTime": at.strftime("%d-%b-%Y %H:%M:%S"),
            "depth": {k: [{"price": float(p), "quantity": q} for p, q in reply[k]] for k in ("buy", "sell")}}]}}

    monkeypatch.setattr(fake, "fetch_quote", fetch, raising=False)
    monkeypatch.setattr("app.market_data.routes._in_market_session", lambda dt: True)
    monkeypatch.setattr(live_safety, "QUOTE_SECONDS", 0.05)
    monkeypatch.setattr(live_safety, "QUOTE_RETRY_SECONDS", 0.1)
    monkeypatch.setattr(angel_one_feed, "call_in_feed_thread", lambda fn: (fn(), True)[1])
    monkeypatch.setitem(angel_one_feed.last_tick_at_by_token, TOKEN, datetime.now(timezone.utc))
    yield uid, eng, fake, sl, tgt, reply, asked, noted
    eng.setup.state = ThreeCandleState.POSITION_CLOSED
    assert _wait_for(lambda: not live_safety._QUOTES)


def _watch(uid, eng, fake):
    WATCH(uid, "CE", eng, {"token": TOKEN}, fake)


def test_missed_target_is_seen_and_sold_once(quotes):
    uid, eng, fake, sl, tgt, reply, asked, noted = quotes
    _watch(uid, eng, fake)
    assert _wait_for(lambda: len(asked) >= 3)
    assert asked[0] == ("FULL", "NFO", TOKEN) and not market_sells(fake) and not noted
    fake.fill_price = tgt
    reply["ltp"] = tgt
    assert _wait_for(lambda: market_sells(fake))
    time.sleep(0.3)
    assert len(market_sells(fake)) == 1 and int(market_sells(fake)[0]["quantity"]) == 130 and noted
    assert fake.net[SYMBOL] == 0


@pytest.mark.parametrize("below", ["0", "1"])
def test_missed_stop_loss_is_seen_from_the_sellers(quotes, below):
    uid, eng, fake, sl, tgt, reply, asked, _noted = quotes
    fake.fill_price = sl - 1
    reply["sell"], reply["buy"] = [(sl - D(below), 650)], [(sl - 2, 650)]
    _watch(uid, eng, fake)
    assert _wait_for(lambda: market_sells(fake))
    time.sleep(0.2)
    assert len(market_sells(fake)) == 1


def test_old_quote_or_no_answer_never_sells(quotes):
    uid, eng, fake, sl, tgt, reply, asked, _noted = quotes
    reply.update(ltp=sl - 5, age=30)
    _watch(uid, eng, fake)
    assert _wait_for(lambda: len(asked) >= 3)
    reply["down"] = True
    n = len(asked)
    assert _wait_for(lambda: len(asked) >= n + 2)
    assert eng.setup.state == ThreeCandleState.POSITION_OPEN and not market_sells(fake)


def test_one_watch_per_position_ending_with_it(quotes):
    uid, eng, fake, *_rest, asked, _noted = quotes
    for _ in range(5):
        _watch(uid, eng, fake)
    assert sum(t.name == "quote-CE" for t in threading.enumerate()) == 1
    assert _wait_for(lambda: asked)
    eng.setup.state = ThreeCandleState.POSITION_CLOSED
    assert _wait_for(lambda: not live_safety._QUOTES)
    n = len(asked)
    _watch(uid, eng, fake)
    time.sleep(0.2)
    assert len(asked) == n


def test_quotes_run_on_the_tick_thread():
    feed, seen = AngelOneFeed(), []
    assert feed.call_in_feed_thread(lambda: seen.append(0)) is False
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    feed._loop, feed._running = loop, True
    try:
        assert _wait_for(loop.is_running)
        assert feed.call_in_feed_thread(lambda: seen.append(threading.current_thread()))
        assert _wait_for(lambda: seen) and seen == [t]
    finally:
        loop.call_soon_threadsafe(loop.stop)
        t.join(2)
        loop.close()


def test_dispatcher_sells_when_the_buyers_reach_the_target(held, monkeypatch):
    """The whole way of one Snap Quote: feed -> dispatcher -> engine -> one MARKET SELL."""
    from app.market_data import routes as md
    from app.strategy import user_strategy_registry as usr

    uid, eng, fake, sl, tgt, _noted = held
    monkeypatch.setattr(md, "_in_market_session", lambda dt: True)
    monkeypatch.setattr(usr, "get_active_dual_engine_contexts",
                        lambda: [(uid, {"CE": eng}, {"CE": {"token": TOKEN, "symbol": SYMBOL, "lots": 2}})])
    monkeypatch.setattr(usr, "get_active_user_strategy_engines", lambda: {})
    monkeypatch.setattr(angel_one_feed, "simulated", False)
    feed = AngelOneFeed()
    feed.add_tick_callback(md._strategy_tick_dispatcher)
    mid, target = int((sl + tgt) / 2 * 100), int(tgt * 100)
    feed._handle_raw_message(packet(TOKEN, mid, ((mid - 5, 650),), ((mid + 5, 650),)))
    time.sleep(0.1)
    assert eng.setup.state == ThreeCandleState.POSITION_OPEN and not market_sells(fake)
    fake.fill_price = tgt
    feed._handle_raw_message(packet(TOKEN, mid, ((target + 5, 650),), ((target + 10, 650),)))
    assert _wait_for(lambda: market_sells(fake))
    assert len(market_sells(fake)) == 1
