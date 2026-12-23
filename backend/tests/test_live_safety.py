"""LIVE mode safety: whatever goes wrong around an order (restart, database error, lost reply, failed
cancel, silent feed, a button pressed at the wrong moment), a real position keeps its SL / target and
is never sold twice. Fake Angel One, in-memory SQLite."""
from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.error
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool

from app import db as app_db
from app.broker import registry as reg_mod
from app.broker.angel_one import AngelOneAdapter
from app.broker.base import BrokerType
from app.broker.registry import get_user_broker_registry
from app.execution import live_resting, live_safety, paper_bridge
from app.execution.live_lease import LiveLease, LiveTradingLeaseRecord
from app.execution.live_state import real_exposure
from app.execution.paper_bridge import handle_strategy_signals
from app.strategy import user_strategy_registry as usr
from app.strategy.three_candle_engine import ThreeCandleState
from app.strategy.user_strategy_registry import get_user_dual_strategy_engines
from tests.test_live_execution import (  # noqa: F401
    SYMBOL, TOKEN, _build_setup_and_breakout, _confirmations_done, _tick, _wait_for, live_user,
)
from tests.test_live_resting import _valid_setup
from tests.test_multi_user_isolation import create_test_app, setup_user

RATE_LIMITED = lambda: urllib.error.HTTPError("u", 403, "exceeding access rate", {}, None)  # noqa: E731


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(live_safety, "AUDIT_SECONDS", 0.0)
    monkeypatch.setattr(live_safety, "AUDIT_RETRY_SECONDS", 0.0)
    monkeypatch.setattr(live_safety, "RECHECK_SECONDS", 0.0)
    monkeypatch.setattr(live_safety, "DEMAT_CHECK_SECONDS", 0.0)
    monkeypatch.setattr(live_resting, "STATUS_CHECK_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(live_resting, "TARGET_CHECK_SECONDS", 0.0)
    monkeypatch.setattr(live_resting, "CANCEL_RETRY_SECONDS", 0.0)
    monkeypatch.setattr(paper_bridge, "_LIVE_CONFIRM_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(paper_bridge, "_EXIT_POLL_SECONDS", 0.05)
    monkeypatch.setattr(paper_bridge, "_UNKNOWN_RECHECK_SECONDS", 0.02)
    monkeypatch.setattr(paper_bridge, "_SAVE_RETRY_SECONDS", (0.05, 0.1, 0.2))
    # No live price in these tests unless a test sends one.
    monkeypatch.setattr(live_safety, "rest_price_guard", lambda *a, **k: None)


def wrap(fake, hook):
    """hook(path, payload, real) answers a request; real() is the normal fake broker."""
    real = fake._smartapi_request

    def _req(path, payload=None, method="GET", timeout=10.0):
        return hook(path, payload, lambda: real(path, payload, method, timeout))

    fake._smartapi_request = _req


def margin_check(fake):
    """A small account: a SELL beyond what is held and not already on sale is refused."""
    def hook(path, payload, real):
        if path.endswith("/placeOrder") and payload["transactiontype"] == "SELL":
            sym = payload["tradingsymbol"]
            on_sale = sum(int(o["quantity"]) for o in fake.orders.values()
                          if o["tradingsymbol"] == sym and o["transactiontype"] == "SELL"
                          and o["orderstatus"] in ("open", "trigger pending"))
            if int(payload["quantity"]) > fake.net.get(sym, 0) - on_sale:
                fake.outcomes.insert(0, "rejected")
        return real()

    wrap(fake, hook)


def market_sells(fake):
    return [p for p in fake.placed if p["transactiontype"] == "SELL" and p["ordertype"] == "MARKET"]


def open_position(uid, eng, fake):
    ts = _build_setup_and_breakout(uid, eng, fake)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)
    assert _wait_for(lambda: len(fake.placed) == 2)
    _confirmations_done()
    assert fake.net[SYMBOL] == 130
    return ts


def sl_tick(uid, eng, ts, price="80", after=30, fake=None):
    if fake is not None:
        fake.fill_price = Decimal(price)
        fake.trade(price)
    t = ts + timedelta(seconds=after)
    eng.process_tick(Decimal(price), t)
    handle_strategy_signals(eng, _tick(price, t), user_id=uid, side="CE", lots=2)
    _confirmations_done(5)


def passes(n=1):
    for _ in range(n):
        live_resting.reconcile_once()


def restart(uid, lots=2):
    """A deploy: every in-memory engine, contract binding and order tracker is gone."""
    live_resting.reset()
    with usr._REGISTRY_LOCK:
        for store in (usr._user_side_engines, usr._user_strategy_engines, usr._user_contract_bindings):
            store.pop(uid, None)
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        eng = get_user_dual_strategy_engines(uid, s)["CE"]
    with usr._REGISTRY_LOCK:
        usr._user_contract_bindings[uid] = {"CE": {"symbol": SYMBOL, "token": TOKEN, "lots": lots, "lot_size": 65}}
    return eng


def algo_position(eng):
    return eng.setup.has_active_position and eng.setup.state == ThreeCandleState.POSITION_OPEN


# --------------------------------------------------------------- 1. LIVE survives a restart


def _login_reply(self, req, timeout):
    class _R:
        __enter__ = lambda s: s
        __exit__ = lambda s, *a: False
        read = lambda s: json.dumps(
            {"status": True, "data": {"jwtToken": "J", "refreshToken": "R", "feedToken": "F"}}).encode()
    return _R()


@pytest.mark.parametrize("route_saved", [True, False])
def test_live_mode_is_still_live_after_a_restart(monkeypatch, route_saved):
    from app.broker.models import BrokerAccountConfigRecord as Cfg

    app, factory, _ = create_test_app(monkeypatch)
    monkeypatch.setattr("app.market_data.routes.start_angel_one_feed_from_broker", lambda *a, **k: {"success": True})
    monkeypatch.setattr(AngelOneAdapter, "_open", _login_reply)
    client = TestClient(app, base_url="http://testserver")
    user, csrf = setup_user(client, "Restart", "RSTART1", "rst@example.com")
    uid = user["id"]
    assert client.post("/api/v1/brokers/ANGEL_ONE/connect", headers=csrf, json={
        "api_key": "abcdefghij", "client_code": "TEST01", "password": "0000", "totp": "123456"}).status_code == 200
    assert client.put("/api/v1/brokers/live/enable", json={"confirmation": True}, headers=csrf).status_code == 200
    with factory() as s:
        row = s.query(Cfg).filter(Cfg.user_id == uid).one()
        assert row.is_active_route  # saved together with LIVE
        if not route_saved:  # accounts switched to LIVE before this was saved
            row.is_active_route = False
            s.commit()
    with reg_mod._REGISTRY_LOCK:
        reg_mod._user_broker_registries.pop(uid)
    with factory() as s:
        s.info["user_id"] = uid
        assert get_user_broker_registry(uid, db=s).is_live_trading_enabled()


def test_unreadable_broker_rows_are_never_treated_as_paper(monkeypatch):
    _app, factory, _ = create_test_app(monkeypatch)

    class BadSession:
        info: dict = {}

        def scalars(self, *a, **k):
            raise OperationalError("SSL closed", None, Exception("db"))

        def rollback(self):
            pass

    monkeypatch.setattr(reg_mod, "_RESTORE_RETRY_SECONDS", 0.0)
    first = get_user_broker_registry("u-restore", db=BadSession())
    assert first.restore_failed and "u-restore" not in reg_mod._user_broker_registries
    monkeypatch.setattr(app_db, "SessionLocal", lambda: BadSession())
    with pytest.raises(reg_mod.BrokerStateUnknown):
        paper_bridge.is_paper_trading_mode("u-restore")
    with factory() as s:
        assert not get_user_broker_registry("u-restore", db=s).restore_failed  # read again once the DB is back
    reg_mod._user_broker_registries.pop("u-restore", None)


# --------------------------------------------------------------- 2. contract list


def _scrip(expiry, strike, kind="CE", name="NIFTY", token="1"):
    raw = datetime.strptime(expiry, "%Y-%m-%d").strftime("%d%b%Y").upper()
    return {"token": token, "symbol": f"{name}{raw[:5]}{raw[-2:]}{strike}{kind}", "name": name, "expiry": raw,
            "strike": f"{strike * 100}.000000", "lotsize": "65", "instrumenttype": "OPTIDX", "exch_seg": "NFO",
            "tick_size": "5.000000"}


def test_contract_list_is_read_from_a_stream_and_replaces_the_old_one(monkeypatch):
    from app.options import instrument_refresh as ir
    from app.options.live_market_service import LiveNiftyOptionService

    svc = LiveNiftyOptionService()
    monkeypatch.setattr("app.options.live_market_service.live_option_service", svc)
    old_symbol = next(iter(svc._by_symbol))
    today = datetime.now(ir.IST).date()
    e1, e2 = (today + timedelta(days=d) for d in (3, 10))
    rows = [_scrip(e.isoformat(), 20000 + 50 * i, k, token=f"{n}{i}{k}")
            for n, e in enumerate((e1, e2)) for i in range(100) for k in ("CE", "PE")]
    rows += [_scrip(e1.isoformat(), 50000, name="BANKNIFTY"), _scrip("2020-01-07", 9000)]
    blob = json.dumps(rows).encode()
    assert ir.refresh_once(blob[i:i + 777] for i in range(0, len(blob), 777))
    assert svc.nearest_expiry() == e1 and sorted(svc._by_expiry) == [e1.isoformat(), e2.isoformat()]
    assert svc.find_nearest_contract(20050.0, e2.isoformat(), "PE")["expiry_date"] == e2.isoformat()
    assert svc.get_instrument_by_symbol(old_symbol)  # an old contract can still be looked up
    assert not ir.refresh_once([b"[]"]) and svc.nearest_expiry() == e1  # a broken download changes nothing


def test_contract_refresh_is_due_at_start_and_every_morning():
    from app.options.instrument_refresh import IST, InstrumentRefresher

    r = InstrumentRefresher()
    now = datetime(2026, 12, 23, 7, 0, tzinfo=IST)
    assert r.due(now)
    r._done_for = date(2026, 12, 22)
    assert not r.due(now) and r.due(now.replace(hour=8, minute=31))
    r._done_for = date(2026, 12, 23)
    assert not r.due(now.replace(hour=12)) and r.due(now.replace(day=24, hour=9))


def test_live_never_buys_an_expired_or_unasked_or_far_expiry(live_user, monkeypatch):
    from app.risk import guard

    uid, eng, fake = live_user
    assert guard.live_contract_block_reason(uid, SYMBOL, "CE") is None
    with usr._REGISTRY_LOCK:
        usr._user_contract_bindings[uid]["CE"]["requested_expiry"] = "2026-12-01"
    assert "chosen expiry" in guard.live_contract_block_reason(uid, SYMBOL, "CE")
    with usr._REGISTRY_LOCK:
        usr._user_contract_bindings[uid]["CE"].pop("requested_expiry")
    monkeypatch.setattr(guard, "_today_ist", lambda: date(2026, 12, 9))
    assert "expired" in guard.live_contract_block_reason(uid, SYMBOL, "CE")
    monkeypatch.setattr(guard, "_today_ist", lambda: date(2026, 12, 30))
    from app.options.live_market_service import live_option_service
    far = live_option_service.find_nearest_contract(25500.0, "2027-01-25", "CE")["symbol"]
    assert "out of date" in guard.live_contract_block_reason(uid, far, "CE")
    get_user_broker_registry(uid)._live_trading_enabled = False
    assert guard.live_contract_block_reason(uid, far, "CE") is None  # PAPER is not affected

    monkeypatch.setattr(guard, "_today_ist", lambda: date(2026, 12, 9))
    get_user_broker_registry(uid)._live_trading_enabled = True
    _valid_setup(eng)
    fake.trade("104")
    passes()
    assert fake.placed == []


# --------------------------------------------------------------- 3-4. restart


def test_stop_loss_works_right_after_a_restart(live_user):
    uid, eng, fake = live_user
    ts = open_position(uid, eng, fake)
    margin_check(fake)
    eng2 = restart(uid)
    sl_tick(uid, eng2, ts, "80", fake=fake)  # before the reconciler had any chance to run
    assert fake.orders["ORD2"]["orderstatus"] == "cancelled"
    assert fake.net[SYMBOL] == 0 and len(market_sells(fake)) == 1
    assert eng2.setup.state == ThreeCandleState.POSITION_CLOSED


def test_restored_position_starts_the_reconciler_and_adopts_its_target(live_user, monkeypatch):
    uid, eng, fake = live_user
    ts = open_position(uid, eng, fake)
    eng2 = restart(uid, lots=1)  # the lots box was changed meanwhile
    started = []
    monkeypatch.setattr(live_resting, "ensure_running", lambda: started.append(1))
    handle_strategy_signals(eng2, _tick("106", ts), user_id=uid, side="CE", lots=1)
    assert started
    passes()
    assert live_resting.get(uid, "CE", "TARGET").order_id == "ORD2"
    assert eng2.setup.entry_quantity == 130
    sl_tick(uid, eng2, ts, "80", fake=fake)
    assert fake.net[SYMBOL] == 0  # all of it, not just one lot


def test_order_book_error_after_a_restart_is_tried_again_and_blocks_new_buys(live_user):
    uid, eng, fake = live_user
    down = {"on": True}

    def hook(path, payload, real):
        if path.endswith("/getOrderBook") and down["on"]:
            raise RATE_LIMITED()
        return real()

    wrap(fake, hook)
    _valid_setup(eng)
    fake.trade("104")
    passes(3)
    assert fake.placed == []  # an older BUY might still be resting: look first
    down["on"] = False
    passes()
    assert len(fake.placed) == 1


def test_buy_filled_while_the_server_was_down_gets_its_sl_and_target(live_user):
    uid, eng, fake = live_user
    ts = _valid_setup(eng)
    fake.trade("104")
    passes()
    eng2 = restart(uid)
    fake.trade("105")  # fills during the deploy
    passes()
    assert algo_position(eng2) and eng2.setup.entry_quantity == 130
    assert eng2.setup.stop_loss_level == Decimal("89.50")
    assert [p["price"] for p in fake.placed if p["transactiontype"] == "SELL"] == ["117.00"]
    sl_tick(uid, eng2, ts, "80", fake=fake)
    assert fake.net[SYMBOL] == 0


def test_target_filled_while_the_server_was_down_closes_the_position(live_user, monkeypatch):
    uid, eng, fake = live_user
    open_position(uid, eng, fake)
    eng2 = restart(uid)
    fake.trade("117")
    assert fake.net[SYMBOL] == 0
    passes()
    assert not eng2.setup.has_active_position and eng2.setup.option_exit_avg_price == Decimal("117")
    assert market_sells(fake) == []


def test_restored_buy_that_never_filled_is_dropped(live_user, monkeypatch):
    uid, eng, fake = live_user
    monkeypatch.setattr(paper_bridge, "_start_background", lambda name, target: None)  # server dies here
    fake.trade("106")
    _build_setup_and_breakout(uid, eng, None)
    assert eng.setup.state == ThreeCandleState.ORDER_PENDING
    eng2 = restart(uid)
    assert eng2.setup.has_active_position  # unknown at first: protected
    passes(2)
    assert fake.orders["ORD1"]["orderstatus"] == "cancelled"
    assert not eng2.setup.has_active_position and fake.net.get(SYMBOL, 0) == 0


def test_positions_of_a_paused_user_are_protected_after_a_restart(live_user, monkeypatch):
    from app.strategy import algo_state

    uid, eng, fake = live_user
    open_position(uid, eng, fake)
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        algo_state.set_algo_running(uid, False, s, reason="PAUSED")
    monkeypatch.setattr(algo_state, "app_db", app_db)
    assert algo_state.users_with_real_positions() == [uid]
    restart(uid)
    assert algo_state.protect_paused_positions() == [uid]
    assert any(u == uid for u, _e, _b in usr.get_active_dual_engine_contexts())


# --------------------------------------------------------------- 5. database down at start


def test_database_down_at_startup_is_retried(monkeypatch):
    import app.main as main

    calls = []

    def start():
        calls.append(1)
        if len(calls) < 3:
            raise OperationalError("could not connect", None, Exception("db waking up"))

    monkeypatch.setattr(main, "_start_services", start)
    monkeypatch.setattr(main, "STARTUP_RETRY_SECONDS", 0.05)

    async def run():
        async with main.lifespan(main.app):
            await asyncio.sleep(0.6)

    asyncio.run(run())
    assert len(calls) == 3


# --------------------------------------------------------------- 6. fill on touch


def test_resting_buy_filled_on_touch_gets_sl_and_target_at_once(live_user):
    uid, eng, fake = live_user
    ts = _valid_setup(eng)
    fake.trade("104")
    passes()
    fake.trade("105")  # exactly C2 high: filled at the exchange, no breakout for the engine
    eng.process_tick(Decimal("105"), ts)
    assert eng.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    passes()
    assert algo_position(eng) and eng.setup.option_entry_avg_price == Decimal("105")
    assert live_resting.get(uid, "CE", "TARGET").price == Decimal("117.00")
    sl_tick(uid, eng, ts, "80", fake=fake)
    assert fake.net[SYMBOL] == 0
    assert len([p for p in fake.placed if p["transactiontype"] == "BUY"]) == 1


# --------------------------------------------------------------- 7. database error at order time


def _persist_fails_once(monkeypatch, state):
    real, hit = paper_bridge.persist_strategy_setup, []

    def flaky(db, setup):
        if setup.state == state and not hit:
            hit.append(1)
            raise OperationalError("connection closed", None, Exception("db"))
        return real(db, setup)

    monkeypatch.setattr(paper_bridge, "persist_strategy_setup", flaky)
    return hit


def test_database_error_right_after_the_buy_keeps_the_position_protected(live_user, monkeypatch):
    uid, eng, fake = live_user
    hit = _persist_fails_once(monkeypatch, ThreeCandleState.ORDER_PENDING)
    ts = open_position(uid, eng, fake)
    assert hit
    sl_tick(uid, eng, ts, "80", fake=fake)
    assert fake.net[SYMBOL] == 0


def test_database_error_after_a_rejected_sell_still_retries(live_user, monkeypatch):
    uid, eng, fake = live_user
    ts = open_position(uid, eng, fake)
    hit = _persist_fails_once(monkeypatch, ThreeCandleState.EXIT_ORDER_PENDING)
    fake.outcomes = ["rejected"]
    sl_tick(uid, eng, ts, "80", 30, fake)
    assert hit and fake.net[SYMBOL] == 130
    sl_tick(uid, eng, ts, "79", 33, fake)
    assert fake.net[SYMBOL] == 0 and eng.setup.state == ThreeCandleState.POSITION_CLOSED


def test_failed_save_is_repeated_in_the_background(live_user, monkeypatch):
    from app.strategy.models import StrategySetupRecord

    uid, eng, fake = live_user
    ts = open_position(uid, eng, fake)
    hit = _persist_fails_once(monkeypatch, ThreeCandleState.POSITION_CLOSED)
    sl_tick(uid, eng, ts, "80", fake=fake)

    def saved():
        with app_db.SessionLocal() as s:
            row = s.query(StrategySetupRecord).filter_by(setup_id=eng.setup.setup_id).one()
            return row.state == "POSITION_CLOSED"

    assert hit and _wait_for(saved)


def test_long_broker_text_does_not_break_the_save(live_user):
    from app.strategy.three_candle_service import persist_strategy_setup

    uid, eng, _fake = live_user
    eng.setup.status_message = eng.setup.invalidation_reason = "x" * 900
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        rec = persist_strategy_setup(s, eng.setup)
        assert len(rec.status_message) == 255 and len(rec.invalidation_reason) <= 255


# --------------------------------------------------------------- 8. strike locked while a BUY is pending


def test_strike_cannot_change_while_a_live_buy_is_pending(live_user, monkeypatch):
    from app.options.live_market_service import live_option_service
    from app.strategy import auto_strike
    from app.strategy.user_strategy_registry import bind_user_dual_contracts

    monkeypatch.setattr(paper_bridge, "_LIVE_CONFIRM_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr("app.risk.guard._today_ist", lambda: date(2026, 12, 23))
    uid, eng, fake = live_user
    c = live_option_service.find_nearest_contract(25700.0, "2026-12-29", "CE")
    eng.instrument_id = eng.setup.instrument_id = eng.setup.selected_contract_id = c["symbol"]
    leg = {"lots": 2, "lot_size": 65, "strike": 25700.0, "expiry_date": "2026-12-29"}
    with usr._REGISTRY_LOCK:
        usr._user_contract_bindings[uid] = {"CE": {**leg, "symbol": c["symbol"], "token": str(c["token"])},
                                            "PE": {**leg, "symbol": "X", "token": None}}
    fake.trade("106")
    _build_setup_and_breakout(uid, eng, None)
    assert eng.setup.state == ThreeCandleState.ORDER_PENDING
    assert auto_strike.apply_moves(uid, {"CE": 25850}, 25750) == {}
    bind_user_dual_contracts(user_id=uid, ce_strike=25850, pe_strike=25700, expiry="2026-12-29")  # by hand
    assert eng.setup.selected_contract_id == c["symbol"] and eng.setup.state == ThreeCandleState.ORDER_PENDING
    fake.trade("105")
    _confirmations_done()
    assert algo_position(eng) and fake.net[c["symbol"]] == 130


# --------------------------------------------------------------- 9. cancel not confirmed


def _cancel_fails(fake, times=3):
    left = {"n": times}

    def hook(path, payload, real):
        if path.endswith("/cancelOrder") and left["n"]:
            left["n"] -= 1
            raise RATE_LIMITED()
        return real()

    wrap(fake, hook)
    return left


def test_unconfirmed_cancel_is_repeated_until_the_order_is_gone(live_user):
    uid, eng, fake = live_user
    left = _cancel_fails(fake)
    fake.trade("106")
    _build_setup_and_breakout(uid, eng, None)
    _confirmations_done()
    assert eng.setup.state == ThreeCandleState.INVALIDATED and fake.orders["ORD1"]["orderstatus"] == "open"
    passes(4)
    assert not left["n"] and fake.orders["ORD1"]["orderstatus"] == "cancelled"
    assert not live_resting.is_tracked("ORD1")


def test_buy_that_fills_before_its_cancel_works_gets_sl_and_target(live_user):
    uid, eng, fake = live_user
    _cancel_fails(fake, times=99)
    fake.trade("106")
    ts = _build_setup_and_breakout(uid, eng, None)
    _confirmations_done()
    fake.trade("105")
    passes(3)
    assert algo_position(eng)
    sl_tick(uid, eng, ts, "80", fake=fake)
    assert fake.net[SYMBOL] == 0


def test_pause_with_a_failing_cancel_never_leaves_an_unwatched_position(live_user):
    uid, eng, fake = live_user
    _valid_setup(eng)
    fake.trade("104")
    passes()
    _cancel_fails(fake, times=99)
    eng.setup.data_feed_valid = False  # Pause
    passes(2)
    assert live_resting.is_tracked("ORD1")
    fake.trade("105")
    passes(3)
    assert algo_position(eng) and not eng.setup.data_feed_valid


def test_stray_buy_without_a_usable_setup_is_sold(live_user):
    uid, eng, fake = live_user
    fake.net[SYMBOL] = 130
    fake.orders["LOST"] = {
        "orderid": "LOST", "tradingsymbol": SYMBOL, "transactiontype": "BUY", "ordertype": "LIMIT",
        "variety": "NORMAL", "ordertag": "ALGOCEdeadbeef", "price": "99.00", "triggerprice": "0",
        "quantity": "130", "filledshares": "130", "averageprice": 99.0, "orderstatus": "complete", "text": "",
    }
    passes(3)
    assert fake.net[SYMBOL] == 0 and len(market_sells(fake)) == 1


def test_manual_orders_of_the_user_are_never_touched(live_user):
    uid, eng, fake = live_user
    row = {"tradingsymbol": SYMBOL, "ordertype": "LIMIT", "variety": "NORMAL", "ordertag": "", "price": "99.00",
           "triggerprice": "0", "quantity": "130", "averageprice": 99.0, "text": ""}
    fake.net[SYMBOL] = 130
    fake.orders["M1"] = {**row, "orderid": "M1", "transactiontype": "BUY", "filledshares": "130", "orderstatus": "complete"}
    fake.orders["M2"] = {**row, "orderid": "M2", "transactiontype": "SELL", "filledshares": "0", "orderstatus": "open"}
    passes(3)
    assert fake.placed == [] and fake.cancelled == [] and fake.net[SYMBOL] == 130


# --------------------------------------------------------------- 10-11. lost replies, no double SELL


def test_buy_whose_reply_and_lookup_were_lost_is_found_again(live_user, monkeypatch):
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
    ts = _build_setup_and_breakout(uid, eng, fake)
    assert eng.setup.state == ThreeCandleState.INVALIDATED and fake.net[SYMBOL] == 130
    down["on"] = False
    passes(2)
    assert algo_position(eng)
    sl_tick(uid, eng, ts, "80", fake=fake)
    assert fake.net[SYMBOL] == 0


def test_unreadable_broker_after_a_sell_never_sells_twice(live_user):
    uid, eng, fake = live_user
    ts = open_position(uid, eng, fake)
    state = {"down": False}

    def hook(path, payload, real):
        if state["down"] and (path.endswith("/getOrderBook") or path.endswith("/getPosition")):
            raise RATE_LIMITED()
        res = real()
        if path.endswith("/placeOrder") and payload["ordertype"] == "MARKET":
            state["down"] = True
        return res

    wrap(fake, hook)
    fake.fill_price = Decimal("89.45")
    fake.trade("89.45")
    t = ts + timedelta(seconds=30)
    eng.process_tick(Decimal("89.45"), t)
    handle_strategy_signals(eng, _tick("89.45", t), user_id=uid, side="CE", lots=2)
    time.sleep(1.0)
    handle_strategy_signals(eng, _tick("89.40", t), user_id=uid, side="CE", lots=2)
    assert len(market_sells(fake)) == 1 and eng.setup.state == ThreeCandleState.EXIT_ORDER_PENDING
    state["down"] = False
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_CLOSED)
    assert fake.net[SYMBOL] == 0 and len(market_sells(fake)) == 1


def test_sell_whose_reply_was_lost_is_not_sent_again(live_user, monkeypatch):
    uid, eng, fake = live_user
    monkeypatch.setattr(AngelOneAdapter, "_PLACE_LOOKUP_DELAY_SECONDS", 0.0)
    ts = open_position(uid, eng, fake)
    state = {"lost": True, "down": False}

    def hook(path, payload, real):
        if state["down"] and (path.endswith("/getOrderBook") or path.endswith("/getPosition")):
            raise RATE_LIMITED()
        res = real()
        if path.endswith("/placeOrder") and state["lost"]:
            state.update(lost=False, down=True)
            raise TimeoutError("The read operation timed out")
        return res

    wrap(fake, hook)
    sl_tick(uid, eng, ts, "80", 30, fake)
    sl_tick(uid, eng, ts, "79", 33, fake)
    assert len(market_sells(fake)) == 1 and eng.setup.has_active_position
    state["down"] = False
    sl_tick(uid, eng, ts, "78", 36, fake)
    assert len(market_sells(fake)) == 1 and fake.net[SYMBOL] == 0
    assert eng.setup.state == ThreeCandleState.POSITION_CLOSED


def test_unconfirmed_buy_rests_no_target_until_it_is_known(live_user):
    uid, eng, fake = live_user
    state = {"down": False}

    def hook(path, payload, real):
        if state["down"] and (path.endswith("/getOrderBook") or path.endswith("/getPosition")):
            raise RATE_LIMITED()
        res = real()
        if path.endswith("/placeOrder"):
            state["down"] = True
        return res

    wrap(fake, hook)
    fake.trade("106")
    _build_setup_and_breakout(uid, eng, None)
    _confirmations_done()
    assert eng.setup.has_active_position and len(fake.placed) == 1  # protected, but no SELL that could go short
    state["down"] = False
    passes(3)
    assert not eng.setup.has_active_position and eng.setup.state == ThreeCandleState.INVALIDATED
    assert fake.orders["ORD1"]["orderstatus"] == "cancelled" and len(fake.placed) == 1


# --------------------------------------------------------------- 12-13. demat


def test_manual_close_in_the_angel_app_cancels_the_target(live_user, monkeypatch):
    monkeypatch.setattr(live_safety, "YOUNG_FILL_SECONDS", 0.0)
    uid, eng, fake = live_user
    open_position(uid, eng, fake)
    fake.net[SYMBOL] = 0
    passes(3)
    assert fake.orders["ORD2"]["orderstatus"] == "cancelled"
    assert not eng.setup.has_active_position
    fake.trade("117")
    assert fake.net[SYMBOL] == 0


def test_manual_part_sale_shrinks_the_target(live_user, monkeypatch):
    monkeypatch.setattr(live_safety, "YOUNG_FILL_SECONDS", 0.0)
    uid, eng, fake = live_user
    open_position(uid, eng, fake)
    fake.net[SYMBOL] = 65
    passes(3)
    assert fake.orders["ORD2"]["orderstatus"] == "cancelled" and fake.placed[-1]["quantity"] == "65"
    fake.trade("117")
    passes(2)
    assert fake.net[SYMBOL] == 0 and not eng.setup.has_active_position


def test_one_odd_demat_answer_changes_nothing(live_user, monkeypatch):
    monkeypatch.setattr(live_safety, "YOUNG_FILL_SECONDS", 0.0)
    uid, eng, fake = live_user
    open_position(uid, eng, fake)
    fake.net[SYMBOL] = 0
    passes()
    fake.net[SYMBOL] = 130
    passes(2)
    assert algo_position(eng) and fake.orders["ORD2"]["orderstatus"] == "open"


def test_lagging_position_book_does_not_skip_the_stop_loss(live_user):
    uid, eng, fake = live_user
    ts = open_position(uid, eng, fake)

    def hook(path, payload, real):
        return {"status": True, "data": None} if path.endswith("/getPosition") else real()

    wrap(fake, hook)
    sl_tick(uid, eng, ts, "80", fake=fake)
    assert fake.net[SYMBOL] == 0 and len(market_sells(fake)) == 1


# --------------------------------------------------------------- 7/12. Emergency Stop


def test_emergency_stop_sells_a_position_the_algo_forgot(live_user):
    from app.risk.square_off import EMERGENCY_STOP, square_off_all_and_stop_algo

    uid, eng, fake = live_user
    open_position(uid, eng, fake)
    eng.setup.has_active_position = False
    eng.setup.state = ThreeCandleState.INVALIDATED
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        report = square_off_all_and_stop_algo(s, uid, EMERGENCY_STOP)
    assert fake.net[SYMBOL] == 0 and fake.orders["ORD2"]["orderstatus"] == "cancelled"
    assert [c.instrument_identifier for c in report.closed] == [SYMBOL] and not report.failed


# --------------------------------------------------------------- 14-16. buttons


@pytest.fixture
def live_client(live_user, monkeypatch):
    uid, eng, fake = live_user
    from app.auth import routes as auth_routes
    from app.broker import routes as broker_routes
    from app.db import get_db
    from app.strategy import routes as strategy_routes

    app = FastAPI()
    app.include_router(auth_routes.router)
    for r in (strategy_routes.router, broker_routes.router):
        app.include_router(r, dependencies=[Depends(auth_routes.require_authenticated_user)])

    def override_db(request: Request = None):
        s = app_db.SessionLocal()
        if request is not None and getattr(getattr(request, "state", None), "user_id", None):
            s.info["user_id"] = request.state.user_id
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr("app.market_data.routes.start_angel_one_feed_from_broker", lambda *a, **k: {"success": True})
    client = TestClient(app, base_url="http://testserver")
    assert client.post("/api/v1/auth/login", json={"client_id": "LIVEX1", "password": "Strong-Password-123!"}).status_code == 200
    return client, {"X-CSRF-Token": client.cookies.get("nifty_csrf", "")}, uid, eng, fake


def test_test_buy_needs_an_explicit_yes_in_live(live_client, monkeypatch):
    client, csrf, uid, eng, fake = live_client
    monkeypatch.setattr("app.risk.guard._today_ist", lambda: date(2026, 12, 23))

    def hook(path, payload, real):
        if path.endswith("/market/v1/quote/"):
            return {"status": True, "data": {"fetched": [{"ltp": 100.0}]}}
        return real()

    wrap(fake, hook)
    fake.trade("100")
    body = {"side": "CE", "ce_strike": 25500, "expiry": "2026-12-29"}
    url = "/api/v1/strategy/three-candle/simulate-entry"
    r = client.post(url, headers=csrf, json=body)
    assert r.status_code == 409 and "REAL order" in r.json()["detail"] and fake.placed == []
    assert client.post(url, headers=csrf, json={**body, "confirm_live": True}).status_code == 200
    _confirmations_done()
    assert fake.placed[0]["transactiontype"] == "BUY"


@pytest.mark.parametrize("method,url", [
    ("put", "/api/v1/brokers/live/disable"),
    ("post", "/api/v1/brokers/ANGEL_ONE/disconnect"),
])
def test_leaving_live_with_an_open_position_is_refused_unless_forced(live_client, method, url):
    client, csrf, uid, eng, fake = live_client
    ts = open_position(uid, eng, fake)
    r = getattr(client, method)(url, headers=csrf)
    assert r.status_code == 409 and SYMBOL in r.json()["detail"]
    assert get_user_broker_registry(uid).is_live_trading_enabled() and algo_position(eng)

    assert getattr(client, method)(url + "?force=true", headers=csrf).status_code == 200
    sl_tick(uid, eng, ts, "80")
    assert eng.setup.has_active_position  # the paper ledger never "closes" a real position
    assert "REAL position" in eng.setup.status_message


def test_changing_the_broker_with_an_open_position_is_refused(live_client):
    client, csrf, uid, eng, fake = live_client
    open_position(uid, eng, fake)
    r = client.put("/api/v1/brokers/active", json={"broker": "ZERODHA"}, headers=csrf)
    assert r.status_code == 409 and get_user_broker_registry(uid).selected_broker == BrokerType.ANGEL_ONE


def test_switching_to_paper_cancels_the_resting_buy_first(live_client):
    client, csrf, uid, eng, fake = live_client
    _valid_setup(eng)
    fake.trade("104")
    passes()
    assert client.put("/api/v1/brokers/live/disable", headers=csrf).status_code == 200
    assert fake.orders["ORD1"]["orderstatus"] == "cancelled"
    fake.trade("105")
    assert fake.net.get(SYMBOL, 0) == 0


def test_sign_out_while_paused_keeps_the_real_position_protected(live_client):
    from app.strategy.algo_state import set_algo_running

    client, csrf, uid, eng, fake = live_client
    ts = open_position(uid, eng, fake)
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        set_algo_running(uid, False, s, reason="PAUSED")
    eng.setup.data_feed_valid = False
    assert client.post("/api/v1/auth/logout", headers=csrf).status_code == 200
    assert usr._user_side_engines[uid]["CE"] is eng and real_exposure(uid) == [SYMBOL]
    sl_tick(uid, eng, ts, "80", fake=fake)
    assert fake.net[SYMBOL] == 0


# --------------------------------------------------------------- 17-19. price feed


class _Ws:
    def __init__(self, messages=(), drop=False):
        self.messages, self.drop, self.sent = list(messages), drop, []

    async def send(self, m):
        self.sent.append(m)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.messages:
            return self.messages.pop(0)
        if self.drop:
            raise ConnectionError("no close frame received or sent")
        await asyncio.Event().wait()


class _WsModule:
    def __init__(self, ws):
        self.ws = ws

    def connect(self, url, **kw):
        ws = self.ws

        class _C:
            async def __aenter__(self):
                return ws

            async def __aexit__(self, *a):
                return False

        return _C()


def _feed(monkeypatch, **limits):
    from app.market_data import angel_one_feed as mod

    for k, v in limits.items():
        monkeypatch.setattr(mod, k, v)
    feed = mod.AngelOneFeed()
    feed.configure("J", "F", "K", "C")
    feed.subscribe("26000")
    feed._running = True
    return feed


def test_silent_connection_sends_heartbeats_and_is_dropped(monkeypatch):
    feed, ws = _feed(monkeypatch, HEARTBEAT_SECONDS=0.05, SILENCE_LIMIT_SECONDS=0.2), _Ws()
    with pytest.raises(ConnectionError, match="no data"):
        asyncio.run(asyncio.wait_for(feed._connect_once(_WsModule(ws)), 3))
    assert ws.sent.count("ping") >= 2


def test_connection_with_pongs_but_no_prices_is_dropped_in_market_hours(monkeypatch):
    def run(open_market):
        feed = _feed(monkeypatch, HEARTBEAT_SECONDS=0.05, SILENCE_LIMIT_SECONDS=9, NO_TICK_LIMIT_SECONDS=0.2)
        monkeypatch.setattr(feed, "_market_open", lambda: open_market)
        feed._last_fresh_tick_at = time.monotonic()
        asyncio.run(asyncio.wait_for(feed._connect_once(_WsModule(_Ws(["pong"]))), 1))

    with pytest.raises(ConnectionError, match="no price"):
        run(True)
    with pytest.raises(asyncio.TimeoutError):
        run(False)  # after market hours a quiet connection is fine


@pytest.mark.parametrize("error,messages,expected", [
    ("no close frame", ["pong"], [1, 1, 1, 1]),            # it worked before: back at once
    ("network unreachable", [], [1, 2, 4, 5, 5, 5]),
    ("server rejected: HTTP 401", [], [1, 2, 4, 8, 16, 32, 60, 60]),
])
def test_reconnect_waits(monkeypatch, error, messages, expected):
    from app.market_data import angel_one_feed as mod

    feed, waits = _feed(monkeypatch), []

    async def fake_sleep(s):
        waits.append(s)
        feed._running = len(waits) < len(expected)

    async def connect(_w):
        feed._got_data = bool(messages)
        raise ConnectionError(error)

    monkeypatch.setattr(mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(feed, "_connect_once", connect)
    asyncio.run(feed._connect_loop())
    assert waits == expected


def test_stop_loss_works_without_any_live_tick(live_user, monkeypatch):
    uid, eng, fake = live_user
    open_position(uid, eng, fake)

    def hook(path, payload, real):
        if path.endswith("/market/v1/quote/"):
            assert payload["exchangeTokens"] == {"NFO": [TOKEN]}
            return {"status": True, "data": {"fetched": [{"ltp": 80.0}]}}
        return real()

    wrap(fake, hook)
    fake.fill_price = Decimal("80")
    live_safety._rest_tick(uid, "CE", eng, TOKEN, fake)
    _confirmations_done()
    assert fake.net[SYMBOL] == 0 and eng.setup.state == ThreeCandleState.POSITION_CLOSED


def test_rest_price_is_used_only_when_the_strike_is_silent(live_user, monkeypatch):
    from app.market_data.angel_one_feed import angel_one_feed

    monkeypatch.undo()  # the real rest_price_guard
    uid, eng, fake = live_user
    calls = []
    eng.setup.has_active_position, eng.setup.order_id = True, "123"
    p = pytest.MonkeyPatch()
    p.setattr(live_safety, "_rest_tick", lambda *a: calls.append(1))
    p.setattr("app.market_data.routes._in_market_session", lambda dt: True)
    p.setattr(live_safety, "REST_PRICE_SECONDS", 0.0)
    try:
        angel_one_feed.last_tick_at_by_token[TOKEN] = datetime.now(timezone.utc)
        live_safety.rest_price_guard(uid, "CE", eng, {"token": TOKEN}, fake)
        assert not calls
        angel_one_feed.last_tick_at_by_token[TOKEN] = datetime.now(timezone.utc) - timedelta(seconds=9)
        live_safety.rest_price_guard(uid, "CE", eng, {"token": TOKEN}, fake)
        assert _wait_for(lambda: calls)
        calls.clear()
        eng.setup.order_id = "PAPER-ORD-1"  # paper positions are not touched
        live_safety.rest_price_guard(uid, "CE", eng, {"token": TOKEN}, fake)
        time.sleep(0.1)
        assert not calls
    finally:
        p.undo()
        eng.setup.has_active_position = False
        angel_one_feed.last_tick_at_by_token.pop(TOKEN, None)


def test_real_session_replaces_the_random_price_feed(monkeypatch):
    from app.market_data import routes as md
    from app.market_data.angel_one_feed import angel_one_feed as feed

    monkeypatch.setattr(md, "_strategy_tick_dispatcher", lambda t: None)
    monkeypatch.setattr(reg_mod, "_user_broker_registries", {})
    started = threading.Event()
    monkeypatch.setattr(feed, "_run_event_loop", started.set)
    sandbox = AngelOneAdapter(sandbox=True)
    assert sandbox.authenticate({"api_key": "x", "client_code": "ANYBODY"}).success
    try:
        md.start_angel_one_feed_from_broker(adapter=sandbox)
        assert feed.simulated
        feed.last_ltp["54321"] = Decimal("1")
        live = AngelOneAdapter(sandbox=True)
        live._connected = live._live_authenticated = True
        live._jwt_token, live._feed_token, live._api_key, live._client_code = "J", "REAL", "K", "C"
        assert md.start_angel_one_feed_from_broker(adapter=live)["success"]
        assert started.wait(2) and not feed.simulated and "54321" not in feed.last_ltp
    finally:
        feed.stop()
        feed._callbacks.clear()
        feed._subscriptions.clear()


def test_random_feed_never_starts_while_someone_has_a_real_session(live_user, monkeypatch):
    from app.market_data import routes as md
    from app.market_data.angel_one_feed import angel_one_feed as feed

    _uid, _eng, fake = live_user
    fake._feed_token = "REAL"
    started = threading.Event()
    monkeypatch.setattr(feed, "_run_event_loop", started.set)
    sandbox = AngelOneAdapter(sandbox=True)
    assert sandbox.authenticate({"api_key": "x", "client_code": "ANYBODY"}).success
    try:
        md.start_angel_one_feed_from_broker(adapter=sandbox)
        assert started.wait(2) and not feed.simulated
    finally:
        feed.stop()
        feed._callbacks.clear()
        feed._subscriptions.clear()


def test_random_prices_never_reach_a_live_user(live_user, monkeypatch):
    from app.market_data import routes as md
    from app.market_data.angel_one_feed import angel_one_feed as feed

    uid, eng, fake = live_user
    ts = open_position(uid, eng, fake)
    monkeypatch.setattr(feed, "simulated", True)
    md._strategy_tick_dispatcher(_tick("50", ts + timedelta(seconds=30)))
    assert algo_position(eng) and market_sells(fake) == []


# --------------------------------------------------------------- 20. one server trades


@pytest.fixture
def lease_db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    LiveTradingLeaseRecord.__table__.create(engine)
    return engine


def test_only_one_server_holds_the_lease(lease_db, monkeypatch):
    old = LiveLease(lease_db, priority=1, name="old", enforced=True)
    new = LiveLease(lease_db, priority=1, name="new", enforced=True)
    laptop = LiveLease(lease_db, priority=0, name="laptop", enforced=True)
    taken = []
    new.on_takeover = lambda: taken.append(1)
    assert old.ensure_owner() and not new.ensure_owner() and not laptop.ensure_owner()
    assert new.holder == "old"
    old.release()  # normal shutdown of the old container
    assert new.renew() and taken == [1] and not old.renew() and not laptop.renew()
    monkeypatch.setattr("app.execution.live_lease.LEASE_SECONDS", -1.0)
    assert new.renew()  # lease already expired = crashed server
    assert laptop.renew()


def test_hosted_server_takes_over_from_a_laptop(lease_db):
    laptop = LiveLease(lease_db, priority=0, name="laptop", enforced=True)
    railway = LiveLease(lease_db, priority=1, name="railway", enforced=True)
    assert laptop.ensure_owner() and railway.ensure_owner()
    assert not laptop.renew() and not laptop.is_owner()


def test_owner_keeps_trading_when_the_database_is_down(lease_db):
    lease = LiveLease(lease_db, priority=1, name="a", enforced=True)
    assert lease.renew()
    LiveTradingLeaseRecord.__table__.drop(lease_db)
    assert lease.renew() and lease.is_owner()
    assert not LiveLease(lease_db, priority=1, name="b", enforced=True).ensure_owner()


def test_second_server_sends_no_live_order(live_user, lease_db, monkeypatch):
    uid, eng, fake = live_user
    LiveLease(lease_db, priority=1, name="railway", enforced=True).renew()
    monkeypatch.setattr("app.execution.live_lease.live_lease", LiveLease(lease_db, priority=0, name="laptop", enforced=True))
    _valid_setup(eng)
    fake.trade("104")
    passes()
    fake.trade("105")
    ts = datetime.now(timezone.utc)
    eng.process_tick(Decimal("105.50"), eng.setup.c3_timestamp + timedelta(seconds=5))
    handle_strategy_signals(eng, _tick("105.50", ts), user_id=uid, side="CE", lots=2)
    assert fake.placed == [] and fake.cancelled == []
    assert "railway" in (eng.setup.status_message or "")


# --------------------------------------------------------------- order status API


def test_single_order_status_is_used_and_falls_back_to_the_order_book():
    a = AngelOneAdapter(sandbox=False)
    row = {"orderid": "7", "uniqueorderid": "U7", "tradingsymbol": SYMBOL, "transactiontype": "BUY", "quantity": "65",
           "filledshares": "65", "averageprice": 105.0, "orderstatus": "complete", "text": ""}
    calls, broken = [], {"on": False}

    def req(path, payload=None, method="GET", timeout=10.0):
        calls.append(path.rsplit("/", 2)[-2:])
        if "/details/" in path:
            if broken["on"]:
                raise RATE_LIMITED()
            return {"status": True, "data": row}
        return {"status": True, "data": [row]}

    a._smartapi_request = req
    a._remember_unique_id(row)
    st = a.fetch_live_order_status("7")
    assert st.is_final and st.filled_quantity == 65 and calls == [["details", "U7"]]
    broken["on"] = True
    assert a.fetch_live_order_status("7").filled_quantity == 65 and calls[-1][-1] == "getOrderBook"


def test_cancelled_order_with_a_part_fill_is_final():
    a = AngelOneAdapter(sandbox=False)
    a._smartapi_request = lambda *x, **k: {"status": True, "data": [{
        "orderid": "7", "quantity": "130", "filledshares": "65", "averageprice": 105, "orderstatus": "cancelled",
        "tradingsymbol": SYMBOL, "transactiontype": "BUY"}]}
    started = time.monotonic()
    st = a.wait_for_order_final("7", timeout_seconds=5)
    assert st.is_final and st.filled_quantity == 65 and time.monotonic() - started < 1
