"""LIVE mode: strike kept over a restart, market calendar, lot size, order history, charges, messages."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app import db as app_db
from app.core.market_calendar import closed_reason, is_trading_day
from app.execution import live_alerts, live_resting
from app.live_account import history
from app.live_account import service as live
from app.strategy import user_strategy_registry as usr
from app.strategy.three_candle_engine import ThreeCandleState
from app.strategy.user_strategy_registry import bind_user_dual_contracts
from tests.test_live_execution import SYMBOL, _build_setup_and_breakout, _confirmations_done, live_user  # noqa: F401
from tests.test_live_medium import exit_client  # noqa: F401
from tests.test_live_safety import _fast, live_client, open_position, passes, sl_tick, wrap  # noqa: F401

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture(autouse=True)
def _clean_history():
    history.reset()
    yield
    history.reset()


# --------------------------------------------------------------- strike after a restart


def _select(uid, strike):
    """The strike the user picked on the page in the morning (kept for the whole day)."""
    from app.options.live_market_service import live_option_service

    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        live_option_service.select_real_live_contract(s, uid, strike, "2026-12-29", "CE")


def _strikes(uid, **kw):
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        b = bind_user_dual_contracts(uid, db=s, **kw)
    return int(b["CE"]["strike"]), int(b["PE"]["strike"]), b["CE"]["expiry_date"], b["CE"]["lots"]


def test_running_algo_keeps_its_last_strike_after_a_restart(live_user):
    from app.strategy.algo_state import resume_user_algo, set_algo_running
    from app.strategy.user_strategy_registry import get_user_dual_bindings

    uid, _eng, _fake = live_user
    _select(uid, 25350)
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        set_algo_running(uid, True, s, ce_strike=25600, pe_strike=25200, expiry="2026-12-29", ce_lots=3, pe_lots=1)
    with usr._REGISTRY_LOCK:  # restart
        usr._user_contract_bindings.pop(uid, None)
    assert _strikes(uid) == (25600, 25200, "2026-12-29", 3)  # the feed starts before the algo is resumed
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        assert resume_user_algo(uid, s)
    assert _strikes(uid)[:2] == (25600, 25200)  # any later feed start
    assert int(get_user_dual_bindings(uid)["CE"]["strike"]) == 25600
    assert _strikes(uid, ce_strike=25700, pe_strike=25200, expiry="2026-12-29")[0] == 25700  # an edit still works


def test_paused_algo_still_uses_the_page_selection(live_user):
    from app.strategy.algo_state import set_algo_running

    uid, _eng, _fake = live_user
    _select(uid, 25350)
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        set_algo_running(uid, True, s, ce_strike=25600, pe_strike=25200, expiry="2026-12-29")
        set_algo_running(uid, False, s)
    with usr._REGISTRY_LOCK:
        usr._user_contract_bindings.pop(uid, None)
    assert _strikes(uid)[0] == 25350


# --------------------------------------------------------------- calendar and lot size


def test_nse_calendar():
    assert closed_reason(date(2026, 12, 25)) == "Christmas"
    assert closed_reason(date(2027, 1, 26)) == "Republic Day"
    assert closed_reason(date(2026, 12, 26)) == "Saturday"
    # the January 2027 NIFTY expiries (26 January is a holiday, so the monthly one is on the 25th)
    assert all(is_trading_day(date(2027, 1, d)) for d in (5, 12, 19, 25))
    assert is_trading_day(date(2031, 1, 1))  # no list yet: treated as open


def test_market_session_is_closed_on_a_holiday():
    from app.execution.live_lease import LiveLease
    from app.market_data.routes import _in_market_session

    at = datetime(2026, 12, 24, 11, 0, tzinfo=IST)
    assert _in_market_session(at) and LiveLease.in_window(at)
    assert not _in_market_session(at + timedelta(days=1)) and not LiveLease.in_window(at + timedelta(days=1))


def test_lot_size_comes_from_the_exchange_list(live_user, monkeypatch):
    from app.options.live_market_service import live_option_service

    uid, _eng, _fake = live_user
    real = live_option_service.find_nearest_contract
    monkeypatch.setattr(live_option_service, "find_nearest_contract", lambda *a, **k: {**real(*a, **k), "lotsize": 75})
    with usr._REGISTRY_LOCK:
        usr._user_side_engines[uid]["CE"].setup.has_active_position = False
    with app_db.SessionLocal() as s:
        s.info["user_id"] = uid
        assert bind_user_dual_contracts(uid, db=s, ce_strike=25500, pe_strike=25500, expiry="2026-12-29")["CE"]["lot_size"] == 75


def test_quantity_above_the_nse_freeze_limit_is_refused(live_user):
    from app.risk.guard import freeze_block_reason, live_contract_block_reason

    uid, _eng, _fake = live_user
    assert freeze_block_reason(27, 65) is None
    assert "at most 27 lots" in freeze_block_reason(28, 65)
    with usr._REGISTRY_LOCK:
        usr._user_contract_bindings[uid]["CE"]["lots"] = 28
    assert "1755" in live_contract_block_reason(uid, SYMBOL, "CE")


@pytest.mark.parametrize("day,lots,expected", [
    (datetime(2026, 12, 25, 10, 0, tzinfo=IST), 1, "market is closed today (Christmas)"),
    (datetime(2026, 12, 24, 10, 0, tzinfo=IST), 28, "at most 27 lots"),
])
def test_live_start_says_why_it_cannot_start(live_client, monkeypatch, day, lots, expected):
    client, csrf, _uid, _eng, _fake = live_client
    monkeypatch.setattr("app.strategy.routes._assert_algo_start_allowed", lambda db: None)

    class D(datetime):
        @classmethod
        def now(cls, tz=None):
            return day.astimezone(tz)

    monkeypatch.setattr("datetime.datetime", D)
    r = client.post("/api/v1/strategy/automation/start", headers=csrf, json={"ce_strike": 25500, "ce_lots": lots})
    monkeypatch.undo()
    assert r.status_code == 409 and expected in r.json()["detail"]


# --------------------------------------------------------------- history


def _order(oid, side, qty, price, at, tag="", symbol=SYMBOL, **kw):
    return {"orderid": oid, "tradingsymbol": symbol, "transactiontype": side, "quantity": str(qty), "filledshares": str(qty),
            "averageprice": price, "price": "0", "orderstatus": "complete", "ordertype": "MARKET", "ordertag": tag,
            "updatetime": f"08-Dec-2026 {at}", "exchange": "NFO", **kw}


def test_two_trades_on_one_strike_stay_two_rows_with_charges():
    from app.portfolio.service import calculate_fno_charges

    trades = history.trades_from_orders([
        _order("1", "BUY", 65, 100, "10:00:00", "ALGOECEaaaaaaaa"),
        _order("2", "SELL", 65, 112, "10:05:00", "ALGOTCEaaaaaaaa"),
        _order("3", "BUY", 65, 90, "11:00:00", "ALGOECEbbbbbbbb"),
        _order("4", "SELL", 65, 80, "11:09:00", "EXITCEbbbbbbbb", exit_reason="STOP_LOSS"),
    ])
    assert [(t["average_entry_price"], t["average_exit_price"], t["exit_reason"]) for t in trades] == [
        ("100.00", "112.00", "TARGET"), ("90.00", "80.00", "STOP_LOSS")]
    first = trades[0]
    costs = calculate_fno_charges("BUY", 65, Decimal("100")).total_charges + calculate_fno_charges("SELL", 65, Decimal("112")).total_charges
    assert first["gross_realized_pnl"] == "780.00" and Decimal(first["transaction_costs"]) == costs
    assert Decimal(first["net_realized_pnl"]) == Decimal("780") - costs


def test_manual_orders_are_paired_and_a_manual_sell_closes_the_algo_trade():
    trades = history.trades_from_orders([
        _order("1", "BUY", 130, 100, "10:00:00", "ALGOECEaaaaaaaa"),
        _order("2", "SELL", 65, 110, "10:05:00", "ALGOTCEaaaaaaaa"),
        _order("3", "SELL", 65, 104, "10:06:00"),  # by hand in the Angel One app
        _order("4", "BUY", 65, 50, "11:00:00"),
        _order("5", "SELL", 65, 55, "11:01:00"),
        _order("6", "BUY", 65, 60, "12:00:00"),  # still open
    ])
    assert [(t["exit_quantity"], t["average_exit_price"], t["exit_reason"], t["status"]) for t in trades] == [
        (130, "107.00", "CLOSED_IN_ANGEL_ONE", "CLOSED"), (65, "55.00", "MANUAL", "CLOSED")]


def test_order_book_of_earlier_days_is_kept(live_user, monkeypatch):
    uid, _eng, fake = live_user
    yesterday = [_order("1", "BUY", 65, 100, "10:00:00", "ALGOECEaaaaaaaa"),
                 _order("2", "SELL", 65, 90, "10:05:00", "EXITCEaaaaaaaa")]
    history.note_exit("2", "STOP_LOSS")
    history.save_orders(uid, yesterday)
    history.reset()  # restart: the reason is still in the database
    history.save_orders(uid, yesterday)
    live.clear_live_account_cache(uid)
    assert [o["order_id"] for o in live.live_orders(uid, order_date="2026-12-08")] == ["2", "1"]
    trade = live.live_trades(uid, trade_date="2026-12-08")[0]
    assert trade["exit_reason"] == "STOP_LOSS" and trade["gross_realized_pnl"] == "-650.00"
    assert live.live_trades(uid)[0]["id"] == trade["id"]  # the list without a date has it too
    book = live.live_pnl_history(uid)
    assert [d["date"] for d in book["days"]] == ["2026-12-08"] and book["totals"]["losses"] == 1
    assert book["totals"]["net"] == trade["net_realized_pnl"]


def test_history_belongs_to_one_user_only(live_user):
    uid, _eng, _fake = live_user
    history.save_orders(uid, [_order("1", "BUY", 65, 100, "10:00:00")])
    assert history.stored_days(uid) and history.stored_days("someone-else") == {}


def test_live_popup_shows_live_trades_not_the_paper_ledger(exit_client):
    client, csrf, uid, eng, fake = exit_client
    ts = open_position(uid, eng, fake)
    sl_tick(uid, eng, ts, "80", fake=fake)
    passes()
    live.clear_live_account_cache(uid)
    body = client.get("/api/v1/live/pnl-history", headers=csrf).json()
    item = body["days"][0]["items"][0]
    assert item["instrument"] == SYMBOL and item["exit_reason"] == "STOP_LOSS" and item["quantity"] == 130
    assert Decimal(item["gross"]) == (Decimal("80") - Decimal("105")) * 130 and Decimal(item["costs"]) > 0
    summary = client.get("/api/v1/live/portfolio/summary", headers=csrf).json()
    assert summary["losing_trades"] == 1 and Decimal(summary["total_charges"]) == Decimal(item["costs"])


# --------------------------------------------------------------- messages, status, funds, health


def test_missed_buy_names_the_price_of_the_order(live_user):
    uid, eng, fake = live_user
    fake.trade("106")
    _build_setup_and_breakout(uid, eng, None)
    _confirmations_done()
    assert eng.setup.state == ThreeCandleState.INVALIDATED
    assert "₹105" in eng.setup.status_message and "105.5" not in eng.setup.status_message


def test_refused_target_is_shown_on_the_page(live_user):
    uid, eng, fake = live_user
    live_alerts._NOTICES.clear()
    fake.outcomes = ["complete", "rejected"]
    fake.trade("105")
    _build_setup_and_breakout(uid, eng, fake)
    _confirmations_done()
    passes(2)
    shown = live_alerts.notices(uid)
    assert len(shown) == 1 and "Target LIMIT SELL" in shown[0]["message"] and shown[0]["tone"] == "error"
    assert live_resting.get(uid, "CE", "TARGET") is None and eng.setup.has_active_position


def test_status_error_never_shows_a_live_user_as_paper(live_client, monkeypatch):
    from app.strategy import algo_state

    client, csrf, uid, _eng, _fake = live_client
    monkeypatch.setitem(algo_state._RUNNING_CACHE, uid, (0.0, True))
    monkeypatch.setattr("app.strategy.routes.get_user_dual_strategy_engines",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db")))
    s = client.get("/api/v1/strategy/automation/status", headers=csrf).json()
    assert s["status_error"] and s["execution_mode"] == "LIVE" and s["automation"] == "active"


def test_live_funds_are_the_real_ones(live_client):
    client, csrf, uid, _eng, fake = live_client
    live.clear_live_account_cache(uid)
    live._LAST_GOOD_RMS.pop(uid, None)
    assert client.get("/api/v1/brokers/ANGEL_ONE/funds", headers=csrf).status_code == 409  # unknown: no made-up amount
    wrap(fake, lambda path, payload, real: {"status": True, "data": {"net": "298.72", "availablecash": "298.72"}}
         if path.endswith("getRMS") else real())
    live.clear_live_account_cache(uid)
    assert client.get("/api/v1/brokers/ANGEL_ONE/funds", headers=csrf).json()["available_cash"] == "298.72"


def test_health_check_does_not_need_the_database(monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main

    monkeypatch.setattr(app_db, "SessionLocal", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    assert TestClient(main.app).get("/healthz").json() == {"status": "ok"}


def test_strategy_rules_name_the_real_stop_loss(live_client):
    client, csrf, *_ = live_client
    rules = client.get("/api/v1/strategy/three-candle/status", headers=csrf).json()["strategy_rules"]
    assert "0.50" in rules["stop_loss"]
