"""Big-issue fixes: live daily max loss from the demat, square-off at the user's time, warm-up replay, paper SL gaps."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.execution import live_resting, paper_bridge
from app.execution.paper_bridge import _paper_sl_fill, handle_strategy_signals
from app.risk import guard
from app.risk.schemas import RiskSettingsUpdate
from app.risk.service import update_risk_settings
from app.strategy.three_candle_engine import CandleData, ThreeCandleState, ThreeCandleStrategyEngine
from app.strategy.user_strategy_registry import replay_history_candles
from tests.test_live_execution import SYMBOL, _tick, _wait_for, live_user  # noqa: F401

IST = ZoneInfo("Asia/Kolkata")


# ----------------------------------------------------------------- square-off time


@pytest.mark.parametrize("chosen", [time(11, 0), time(15, 10), time(15, 18), time(15, 25)])
def test_live_square_off_is_exactly_at_the_users_time(live_user, monkeypatch, chosen):
    from app.risk import square_off

    uid, eng, _fake = live_user
    _set_risk(_live_factory(), uid, square_off_time=chosen)
    eng.setup.data_feed_valid = True
    done = []
    monkeypatch.setattr(square_off, "square_off_all_and_stop_algo", lambda s, u, reason: done.append((u, reason)))
    square_off.clear_user_risk_state(uid)
    at = datetime.combine(datetime(2026, 12, 17).date(), chosen, tzinfo=IST)
    square_off.run_intraday_square_off_check(at - timedelta(seconds=1))
    assert done == []
    square_off.run_intraday_square_off_check(at)
    assert done == [(uid, "INTRADAY_SQUARE_OFF")]
    square_off.clear_user_risk_state(uid)


# ----------------------------------------------------------------- live daily max loss


def _set_risk(factory, uid, **kw):
    with factory() as s:
        s.info["user_id"] = uid
        update_risk_settings(s, RiskSettingsUpdate(**kw))
        s.commit()


def _live_factory():
    from app import db as app_db

    return app_db.SessionLocal


def _block(uid, now=None):
    with _live_factory()() as s:
        s.info["user_id"] = uid
        return guard.new_entry_block_reason(s, uid, now)


def test_live_daily_loss_uses_the_demat_pnl_and_blocks_new_entries(live_user, monkeypatch):
    uid, eng, fake = live_user
    _set_risk(_live_factory(), uid, daily_max_loss=Decimal("5000"), square_off_time=time(15, 30))
    noon = datetime(2026, 12, 17, 12, 0, tzinfo=IST)
    monkeypatch.setattr("app.live_account.service.live_daily_pnl", lambda u, db=None: Decimal("-1200"))
    assert _block(uid, noon) is None
    monkeypatch.setattr("app.live_account.service.live_daily_pnl", lambda u, db=None: Decimal("-5000.50"))
    assert "Daily max loss" in _block(uid, noon)
    # Demat unreadable: no new live risk opened blindly.
    monkeypatch.setattr("app.live_account.service.live_daily_pnl", lambda u, db=None: None)
    assert "cannot be checked" in _block(uid, noon)


def test_live_entries_stop_at_the_users_time(live_user, monkeypatch):
    uid, eng, fake = live_user
    _set_risk(_live_factory(), uid, square_off_time=time(15, 18))
    monkeypatch.setattr("app.live_account.service.live_daily_pnl", lambda u, db=None: Decimal("0"))
    assert _block(uid, datetime(2026, 12, 17, 15, 17, tzinfo=IST)) is None
    assert "15:18" in _block(uid, datetime(2026, 12, 17, 15, 18, tzinfo=IST))


def test_blocked_live_breakout_places_no_order(live_user, monkeypatch):
    uid, eng, fake = live_user
    _set_risk(_live_factory(), uid, daily_max_loss=Decimal("5000"), square_off_time=time(23, 59))
    monkeypatch.setattr("app.live_account.service.live_daily_pnl", lambda u, db=None: Decimal("-6000"))
    t0 = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10)
    eng.process_candle(CandleData(open=Decimal("110"), high=Decimal("112"), low=Decimal("95"), close=Decimal("100"), timestamp=t0))
    eng.process_candle(CandleData(open=Decimal("92"), high=Decimal("105"), low=Decimal("90"), close=Decimal("104"),
                                  timestamp=t0 + timedelta(minutes=5)))
    live_resting.reconcile_once()
    assert fake.placed == []  # no resting stop-limit BUY either
    ts = t0 + timedelta(minutes=10, seconds=5)
    fake.trade("105.00")
    eng.process_tick(Decimal("105.50"), ts)
    handle_strategy_signals(eng, _tick("105.50", ts), user_id=uid, side="CE", lots=2)
    assert eng.setup.state == ThreeCandleState.INVALIDATED
    assert "Daily max loss" in (eng.setup.invalidation_reason or "")
    assert fake.placed == []


def test_live_guardrail_exit_uses_demat_pnl(live_user, monkeypatch):
    uid, eng, fake = live_user
    _set_risk(_live_factory(), uid, daily_max_loss=Decimal("5000"), square_off_time=time(23, 59))
    exits = []
    monkeypatch.setattr(paper_bridge, "_execute_live_exit", lambda db, e, t, exit_reason=None, side=None: exits.append(exit_reason))
    monkeypatch.setattr(paper_bridge, "portfolio_summary", lambda db: SimpleNamespace(daily_pnl=Decimal("0")))
    monkeypatch.setattr("app.live_account.service.live_daily_pnl", lambda u, db=None: Decimal("-5200"))
    eng.setup.has_active_position = True
    with _live_factory()() as s:
        s.info["user_id"] = uid
        paper_bridge._check_risk_guardrails_and_square_off(s, eng, is_paper=False, side="CE")
    eng.setup.has_active_position = False
    assert exits == ["DAILY_MAX_LOSS"]  # paper ledger says 0, demat says -5200: demat wins


# ----------------------------------------------------------------- warm-up replay


def _c(t, o, h, l, c):
    return CandleData(open=Decimal(o), high=Decimal(h), low=Decimal(l), close=Decimal(c), timestamp=t)


def _stale_engine():
    eng = ThreeCandleStrategyEngine(SYMBOL)
    eng.setup.selected_contract_id = SYMBOL
    eng.setup.data_feed_valid = True
    eng.setup.state = ThreeCandleState.INVALIDATED  # left over from an earlier day / strike change
    return eng


def test_replay_after_a_stale_setup_finds_todays_waiting_setup():
    t = datetime(2026, 12, 17, 4, 0, tzinfo=timezone.utc)
    eng = _stale_engine()
    applied = replay_history_candles(eng, SYMBOL, [
        _c(t, "100", "102", "95", "96"),                         # C1 red
        _c(t + timedelta(minutes=5), "95", "99", "94", "98"),    # C2 green, breaks 95, under 102
    ])
    assert applied
    assert eng.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert eng.setup.entry_trigger_level == Decimal("99")


def test_replay_never_leaves_a_past_breakout_waiting_to_buy():
    t = datetime(2026, 12, 17, 4, 0, tzinfo=timezone.utc)
    eng = _stale_engine()
    replay_history_candles(eng, SYMBOL, [
        _c(t, "100", "102", "95", "96"),
        _c(t + timedelta(minutes=5), "95", "99", "94", "98"),
        _c(t + timedelta(minutes=10), "98", "101", "97", "100.5"),  # C3 broke 99 in the past
    ])
    assert eng.setup.state != ThreeCandleState.ENTRY_TRIGGERED
    assert eng.setup.state == ThreeCandleState.EXPIRED


def test_replay_is_not_applied_if_a_position_opened_meanwhile():
    t = datetime(2026, 12, 17, 4, 0, tzinfo=timezone.utc)
    eng = _stale_engine()
    eng.setup.has_active_position = True
    assert replay_history_candles(eng, SYMBOL, [_c(t, "100", "102", "95", "96")]) is False


# ----------------------------------------------------------------- paper stop-loss gap


def test_paper_sl_fills_at_level_unless_the_price_gapped():
    tick = lambda px: SimpleNamespace(last_traded_price=Decimal(px))  # noqa: E731
    sl = Decimal("88.00")
    assert _paper_sl_fill(sl, tick("87.95")) == Decimal("88.00")   # normal break: exact SL
    assert _paper_sl_fill(sl, tick("87.15")) == Decimal("88.00")   # within 1% (0.88): exact SL
    assert _paper_sl_fill(sl, tick("85.00")) == Decimal("85.00")   # gapped 3 below: real price
    assert _paper_sl_fill(sl, None) == Decimal("88.00")
    small = Decimal("20.00")                                        # 1% = 0.20 -> minimum 0.50 applies
    assert _paper_sl_fill(small, tick("19.60")) == small
    assert _paper_sl_fill(small, tick("19.40")) == Decimal("19.40")


# ----------------------------------------------------------------- medium fixes


def _open_live_position(uid, eng, fake):
    from tests.test_live_execution import _build_setup_and_breakout, _confirmations_done

    ts = _build_setup_and_breakout(uid, eng, fake)
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_OPEN)
    _confirmations_done()
    return ts


def test_target_filled_at_angel_one_closes_the_position_without_any_tick(live_user, monkeypatch):
    uid, eng, fake = live_user
    _open_live_position(uid, eng, fake)
    assert live_resting.get(uid, "CE", "TARGET") is not None
    fake.trade("117.20")  # the exchange fills the resting 117.00 limit; our ticks never saw it
    monkeypatch.setattr(live_resting, "TARGET_CHECK_SECONDS", 0.0)
    live_resting.reconcile_once()
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_CLOSED)
    assert eng.history[-1].option_exit_avg_price == Decimal("117")
    assert [p for p in fake.placed if p["ordertype"] == "MARKET"] == []  # nothing sold twice


def test_exit_tick_is_queued_not_dropped_while_the_side_is_busy(live_user, monkeypatch):
    uid, eng, fake = live_user
    ts = _open_live_position(uid, eng, fake)
    monkeypatch.setattr(paper_bridge, "_background_supported", lambda: True)
    lock = paper_bridge._get_exec_lock(uid, "CE")
    assert lock.acquire(timeout=5)
    try:
        fake.fill_price = Decimal("89.40")
        fake.trade("89.40")
        eng.process_tick(Decimal("89.40"), ts + timedelta(seconds=30))
        handle_strategy_signals(eng, _tick("89.40", ts + timedelta(seconds=30)), user_id=uid, side="CE", lots=2)
        assert eng.setup.state == ThreeCandleState.STOP_LOSS_TRIGGERED  # busy: nothing sent yet
    finally:
        lock.release()
    assert _wait_for(lambda: eng.setup.state == ThreeCandleState.POSITION_CLOSED, timeout=10)
    assert [p for p in fake.placed if p["ordertype"] == "MARKET"][0]["transactiontype"] == "SELL"


def test_unknown_buy_status_is_rechecked_then_reported(live_user, monkeypatch):
    from sqlalchemy import select

    from app.audit.models import SystemLogRecord

    uid, eng, fake = live_user
    monkeypatch.setattr(paper_bridge, "_UNKNOWN_RECHECK_SECONDS", 0.0)
    calls = {"status": 0}
    monkeypatch.setattr(fake, "wait_for_order_final", lambda *a, **k: None)

    def _no_status(order_id):
        calls["status"] += 1
        return None

    monkeypatch.setattr(fake, "fetch_live_order_status", _no_status)
    monkeypatch.setattr(fake, "fetch_net_quantity", lambda *a, **k: None)
    from tests.test_live_execution import _build_setup_and_breakout, _confirmations_done

    _build_setup_and_breakout(uid, eng, fake)
    _confirmations_done()
    assert calls["status"] == paper_bridge._UNKNOWN_RECHECKS  # asked again before assuming
    assert eng.setup.state == ThreeCandleState.POSITION_OPEN  # still protected by SL / target
    with _live_factory()() as s:
        s.info["user_id"] = uid
        ev = s.scalar(select(SystemLogRecord).where(SystemLogRecord.event == "live_order_status_unknown"))
    assert ev is not None and ev.severity == "ERROR"


def test_contract_fallback_is_reported(live_user):
    from sqlalchemy import select

    from app.audit.models import SystemLogRecord
    from app.strategy.user_strategy_registry import _warn_contract_fallback

    uid, eng, fake = live_user
    with _live_factory()() as s:
        s.info["user_id"] = uid
        _warn_contract_fallback(s, uid, "CE", 25750.0, "2026-12-15",
                                {"symbol": "NIFTY22DEC2625750CE", "strike": 25750.0, "expiry_date": "2026-12-22"})
        _warn_contract_fallback(s, uid, "PE", 25800.0, "2026-12-22",
                                {"symbol": "NIFTY22DEC2625800PE", "strike": 25800.0, "expiry_date": "2026-12-22"})
        s.commit()
        rows = s.scalars(select(SystemLogRecord).where(SystemLogRecord.event == "contract_fallback")).all()
    assert len(rows) == 1 and "2026-12-22" in rows[0].message  # only the real fallback is reported


def test_daily_loss_limit_ignores_reset_daily_pnl(monkeypatch):
    summary = SimpleNamespace(daily_pnl=Decimal("0"), daily_realized_pnl=Decimal("-6000"), daily_unrealized_pnl=None)
    monkeypatch.setattr("app.portfolio.service.portfolio_summary", lambda db: summary)
    assert guard.daily_pnl(object(), "u1", is_live=False) == Decimal("-6000")
