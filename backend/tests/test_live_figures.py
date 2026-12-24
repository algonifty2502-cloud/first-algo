"""LIVE dashboard: Trigger NIFTY, charges per order, and one set of figures everywhere."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app import db as app_db
from app.live_account import history
from app.live_account import service as live
from app.market_data import nifty_history
from tests.test_live_execution import live_user  # noqa: F401
from tests.test_live_medium import exit_client  # noqa: F401
from tests.test_live_safety import _fast, live_client, wrap  # noqa: F401

IST = ZoneInfo("Asia/Kolkata")
SYM = "NIFTY29DEC2625500CE"
D = Decimal


@pytest.fixture(autouse=True)
def _clean():
    history.reset()
    nifty_history.reset()
    live.clear_live_account_cache()
    yield
    history.reset()
    nifty_history.reset()
    live.clear_live_account_cache()


def _o(oid, side, price, at, product="CARRYFORWARD", tag="", status="complete", qty=65, **kw):
    return {"orderid": oid, "tradingsymbol": SYM, "transactiontype": side, "quantity": str(qty),
            "filledshares": str(qty) if status == "complete" else "0", "averageprice": price, "price": price,
            "triggerprice": 0, "orderstatus": status, "ordertype": "LIMIT", "ordertag": tag, "producttype": product,
            "exchange": "NFO", "updatetime": f"23-Dec-2026 {at}", **kw}


# The account's real orders of 23 December 2026. Angel One's own P&L field said 254.80 that day.
DAY = [
    _o("1", "BUY", 98.7, "11:57:01", "INTRADAY", "ALGOECE2a313b30", triggerprice=98.7),
    _o("2", "SELL", 0.0, "12:05:40", "INTRADAY", "ALGOTCE2a313b30", status="cancelled"),
    _o("3", "SELL", 90.65, "12:05:41", "INTRADAY", "EXITCE2a313b30"),
    _o("4", "BUY", 88.75, "12:18:54"), _o("5", "SELL", 93.0, "12:20:11"),
    _o("6", "BUY", 110.0, "13:40:31"), _o("7", "SELL", 107.0, "13:41:22"),
    _o("8", "BUY", 106.3, "13:41:47"), _o("9", "SELL", 117.0, "13:46:56"),
]
POSITIONS = [
    {"tradingsymbol": SYM, "producttype": "INTRADAY", "exchange": "NFO", "netqty": "0", "buyqty": "65", "sellqty": "65",
     "buyavgprice": "98.70", "sellavgprice": "90.65", "ltp": "109.60", "realised": "-523.25", "unrealised": "0", "pnl": "-523.25"},
    {"tradingsymbol": SYM, "producttype": "CARRYFORWARD", "exchange": "NFO", "netqty": "0", "buyqty": "195", "sellqty": "195",
     "buyavgprice": "101.68", "sellavgprice": "105.67", "ltp": "109.60", "realised": "778.05", "unrealised": "0", "pnl": "778.05"},
]


@pytest.fixture
def account(exit_client, monkeypatch):  # noqa: F811
    client, csrf, uid, eng, fake = exit_client
    book = {"orders": [dict(o) for o in DAY], "positions": [dict(p) for p in POSITIONS]}
    monkeypatch.setattr(live, "today_ist", lambda: "2026-12-23")

    def hook(path, payload, real):
        if path.endswith("/getOrderBook"):
            return {"status": True, "data": [dict(o) for o in book["orders"]]}
        if path.endswith("/getPosition"):
            return {"status": True, "data": book["positions"]}
        if path.endswith("getRMS"):
            return {"status": True, "data": {"net": "10306.03", "availablecash": "10306.03", "utiliseddebits": "-30.79"}}
        return real()

    wrap(fake, hook)

    def get(url):
        live.clear_live_account_cache(uid)
        r = client.get(url, headers=csrf)
        assert r.status_code == 200, r.text
        return r.json()

    return get, uid, fake, book


def test_dashboard_popup_orders_and_trades_show_the_same_figures(account):
    get, *_ = account
    s = get("/api/v1/live/portfolio/summary")
    orders = get("/api/v1/live/orders?order_date=2026-12-23")
    trades = get("/api/v1/live/trades?trade_date=2026-12-23")
    popup = get("/api/v1/live/pnl-history")["totals"]
    assert (s["daily_gross_pnl"], s["total_charges"], s["daily_pnl"]) == ("253.50", "247.31", "6.19")
    assert (popup["gross"], popup["costs"], popup["net"]) == ("253.50", "247.31", "6.19")
    assert sum(D(o["charges"]) for o in orders) == D("247.31")
    assert sum(D(t["net_realized_pnl"]) for t in trades) == D("6.19")
    assert (s["realized_gross_pnl"], s["realized_pnl"], s["unrealized_pnl"]) == ("253.50", "6.19", "0.00")
    assert (s["winning_trades"], s["losing_trades"]) == (popup["wins"], popup["losses"]) == (2, 2)
    # Angel One app at the same moment: Trading balance 10,336.82
    assert (s["available_capital"], s["used_capital"], s["total_capital"]) == ("10336.82", "0.00", "10336.82")


@pytest.mark.parametrize("cash,debits,expected", [
    ("10306.03", "-30.79", ("10336.82", "0.00", "10336.82")),    # the real account after closed trades
    ("4395.48", "5908.56", ("4395.48", "5908.56", "10304.04")),   # the real account with a position open
    ("298.72", "0", ("298.72", "0.00", "298.72")),
])
def test_available_capital_is_the_trading_balance_of_the_angel_app(cash, debits, expected):
    f = live._demat_funds({"net": cash, "availablecash": cash, "utiliseddebits": debits})
    assert tuple(live._money(f[k]) for k in ("available", "used", "total")) == expected


def test_multi_broker_card_shows_the_same_balance(account):
    get, uid, *_ = account
    get("/api/v1/live/portfolio/summary")
    card = live.live_broker_card(uid)
    assert (card["available_funds"], card["used_margin"]) == ("10336.82", "0.00")


def test_every_filled_order_has_charges_and_a_cancelled_one_has_none(account):
    get, *_ = account
    by_id = {o["order_id"]: o for o in get("/api/v1/live/orders")}
    assert by_id["2"]["charges"] == "0.00"
    assert all(D(o["charges"]) > 20 for k, o in by_id.items() if k != "2")
    assert D(by_id["1"]["charges"]) + D(by_id["3"]["charges"]) == D("60.57")


def test_open_position_adds_up_too(account):
    get, _uid, _fake, book = account
    book["orders"].append(_o("10", "BUY", 100.0, "14:00:00"))
    book["positions"][1].update(netqty="65", ltp="110.00", unrealised="999", pnl="1777")
    s = get("/api/v1/live/portfolio/summary")
    assert s["daily_gross_pnl"] == "903.50" and s["unrealized_pnl"] == "650.00"  # 253.50 + 65 x 10
    assert D(s["daily_pnl"]) == D("903.50") - D(s["total_charges"])
    assert D(s["daily_realized_pnl"]) == D("6.19")
    assert D(s["daily_realized_pnl"]) + D(s["daily_unrealized_pnl"]) == D(s["daily_pnl"])


# The account's real orders of 24 December 2026 at 14:10, when a hand-placed position was open.
def _24dec(oid, side, price, at, **kw):
    return {**_o(oid, side, price, at, qty=130, **kw), "updatetime": f"24-Dec-2026 {at}"}


OPEN_DAY = [
    _24dec("1", "BUY", 70.0, "10:35:20"),
    _24dec("2", "SELL", 0.0, "10:40:03", status="cancelled", ordertype="STOPLOSS_LIMIT", triggerprice=65.0),
    _24dec("3", "SELL", 74.25, "10:48:22"),
    _24dec("4", "BUY", 71.85, "12:05:50", product="INTRADAY", tag="ALGOCE930a3754"),
    _24dec("5", "SELL", 75.8, "12:07:02", product="INTRADAY", tag="EXITCE930a3754"),
    _24dec("6", "BUY", 51.65, "14:08:30"),
    {**_24dec("7", "SELL", 0.0, "14:09:02", status="open"), "price": 55.0},
]
OPEN_POSITION = {"tradingsymbol": SYM, "producttype": "CARRYFORWARD", "exchange": "NFO", "netqty": "130", "buyqty": "260",
                 "sellqty": "130", "buyavgprice": "60.83", "sellavgprice": "74.25", "netprice": "47.40", "ltp": "52.55",
                 "realised": "1744.60", "unrealised": "-1076.40", "pnl": "669.50"}


def _open_position(orders, **changed):
    rows, _closed = live._position_rows([{**OPEN_POSITION, **changed}], orders)
    return rows[0]


def test_open_position_shows_its_own_entry_and_not_the_days_average():
    p = _open_position(OPEN_DAY)
    assert (p["quantity"], p["average_entry_price"], p["unrealized_pnl"]) == (130, "51.65", "117.00")
    assert p["opened_at"].startswith("2026-12-24T08:38:30")  # 14:08:30 IST
    assert (p["stop_loss_price"], p["target_price"]) == (None, "55.00")


def test_waiting_stop_loss_order_is_shown_and_an_opposite_or_finished_one_is_not():
    stop = {**_24dec("8", "SELL", 0.0, "14:09:10", status="trigger pending", ordertype="STOPLOSS_LIMIT", triggerprice=48.0)}
    other = {**_24dec("9", "BUY", 0.0, "14:09:20", status="open"), "price": 40.0}
    p = _open_position([*OPEN_DAY, stop, other])
    assert (p["stop_loss_price"], p["target_price"]) == ("48.00", "55.00")


def test_added_and_part_sold_quantity_is_averaged():
    more = [*OPEN_DAY, _24dec("8", "BUY", 53.65, "14:10:00")]
    assert _open_position(more, netqty="260")["average_entry_price"] == "52.65"
    assert _open_position([*more, _24dec("9", "SELL", 60.0, "14:11:00")])["average_entry_price"] == "52.65"


def test_open_algo_trade_after_earlier_ones_shows_its_own_fill():
    orders = [*OPEN_DAY, _24dec("8", "BUY", 69.45, "14:20:00", product="INTRADAY", tag="ALGOCE63ad5e00")]
    p = _open_position(orders, producttype="INTRADAY", netprice="65.50", unrealised="1", ltp="70.45")
    assert (p["average_entry_price"], p["unrealized_pnl"], p["target_price"]) == ("69.45", "130.00", None)


def test_position_bought_on_an_earlier_day_keeps_angel_ones_own_figures():
    p = _open_position([], netprice="60.00", unrealised="-968.50")
    assert (p["average_entry_price"], p["unrealized_pnl"]) == ("60.00", "-968.50")


def test_position_of_an_earlier_day_keeps_the_brokers_figure(account):
    get, _uid, _fake, book = account
    book["positions"].append({"tradingsymbol": "NIFTY25JAN2726000CE", "netqty": "65", "ltp": "50", "realised": "0",
                              "unrealised": "120", "pnl": "120", "exchange": "NFO"})
    assert get("/api/v1/live/portfolio/summary")["daily_gross_pnl"] == "373.50"


def test_part_closed_trades_never_count_an_order_twice():
    rows = [_o("1", "BUY", 100, "10:00:00", qty=130), _o("2", "SELL", 110, "10:01:00"), _o("3", "SELL", 90, "10:02:00")]
    total = sum(history.order_charges(r)["transaction_costs"] for r in rows)
    assert D(history.trades_from_orders(rows)[0]["transaction_costs"]) == total


# ------------------------------------------------------------------ Trigger NIFTY


def _at(hms):
    return datetime.fromisoformat(f"2026-12-23T{hms}+05:30")


def test_nifty_of_the_exact_second_is_used(account):
    get, *_ = account
    nifty_history.note(D("25371.10"), _at("11:57:00"))
    nifty_history.note(D("25372.45"), _at("11:57:01"))
    nifty_history.note(D("25380.00"), _at("11:57:02"))
    o = {o["order_id"]: o for o in get("/api/v1/live/orders")}["1"]
    assert (o["trigger_price"], o["trigger_price_exact"]) == ("25372.45", True)  # not the option trigger 98.70


def test_missing_moment_comes_from_the_minute_candle_and_is_marked(account):
    get, uid, fake, _book = account
    asked = []

    def bars(**kw):
        asked.append(kw)
        return [{"timestamp": "2026-12-23T12:18:00+05:30", "open": 25360.0, "close": 25366.0},
                {"timestamp": "2026-12-23T12:20:00+05:30", "open": 25368.0, "close": 25374.0}]

    fake.fetch_historical_candles = bars
    get("/api/v1/live/orders")
    by_id = {o["order_id"]: o for o in get("/api/v1/live/orders")}
    assert (by_id["4"]["trigger_price"], by_id["4"]["trigger_price_exact"]) == ("25365.40", False)  # 54 of 60 seconds
    assert by_id["6"]["trigger_price"] is None  # nothing known: left empty, never invented
    assert len(asked) == 1 and asked[0]["symbol_token"] == "99926000" and asked[0]["interval"] == "ONE_MINUTE"
    assert history.stored_days(uid, "2026-12-23")


def test_stored_five_minute_candle_is_the_last_resort(account):
    from app.market_data.models import CandleRecord

    get, _uid, fake, _book = account
    fake.fetch_historical_candles = lambda **_k: []
    with app_db.SessionLocal() as s:
        s.add(CandleRecord(instrument_id="NIFTY 50", timeframe_minutes=5, source="angel_one", volume=0,
                           timestamp=_at("13:40:00").astimezone(timezone.utc), open=D("25416.10"), high=D("25433.30"),
                           low=D("25407.70"), close=D("25427.70")))
        s.commit()
    get("/api/v1/live/orders")
    o = {o["order_id"]: o for o in get("/api/v1/live/orders")}["6"]
    assert not o["trigger_price_exact"] and D("25416.10") <= D(o["trigger_price"]) <= D("25427.70")


def test_details_survive_a_restart_and_the_exit_reason_comes_from_the_log(account):
    from app.audit.service import record_event

    get, uid, *_ = account
    nifty_history.note(D("25350.00"), _at("12:05:41"))
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        record_event(s, category="live_execution", event="live_exit_submitted", message="x" * 900,
                     instrument_identifier=SYM, details={"order_id": "3", "exit_reason": "STOP_LOSS"})
        s.commit()
    get("/api/v1/live/orders")
    history.reset()
    nifty_history.reset()
    o = {o["order_id"]: o for o in get("/api/v1/live/orders")}["3"]
    assert (o["trigger_price"], o["trigger_price_exact"], o["exit_reason"]) == ("25350.00", True, "STOP_LOSS")
    history.reset()
    live.today_ist = lambda: "2026-12-24"  # the next day: from our own copy
    old = {o["order_id"]: o for o in get("/api/v1/live/orders?order_date=2026-12-23")}["3"]
    assert old["trigger_price"] == "25350.00" and D(old["charges"]) > 0


def test_nifty_memory_ignores_far_ticks_and_simulated_prices(monkeypatch):
    from app.market_data import routes as md
    from app.market_data.angel_one_feed import LiveTick, angel_one_feed

    now = datetime.now(timezone.utc)
    nifty_history.note(D("1"), now - timedelta(seconds=30))
    assert nifty_history.seen_at(now) is None
    nifty = LiveTick(token="26000", exchange_type=1, last_traded_price=D("25400"), exchange_timestamp=now)
    monkeypatch.setattr(angel_one_feed, "simulated", True)
    md._strategy_tick_dispatcher(nifty)
    assert nifty_history.seen_at(now) is None
    monkeypatch.setattr(angel_one_feed, "simulated", False)
    md._strategy_tick_dispatcher(nifty)
    assert nifty_history.seen_at(now) == D("25400")
