"""Emergency Stop and intraday square-off: every open position closes at its strike's live rate
and the algo is stopped (also when nothing is open)."""
from datetime import date, datetime, time, timezone
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.execution.models import PaperOrderRecord, PaperPositionRecord
from app.execution.schemas import PaperFillRequest, PaperOrderRequest
from app.execution.service import apply_paper_fill, place_paper_order
from app.market_data.candle_aggregator import candle_aggregator
from app.options.schemas import SimulatedMasterRequest
from app.options.service import build_simulated_master
from app.portfolio.schemas import PortfolioAccountUpdate
from app.portfolio.service import update_portfolio_account
from app.broker.registry import clear_user_broker_registry
from app.risk import square_off
from app.risk.schemas import RiskSettingsUpdate
from app.risk.service import update_risk_settings
from app.strategy.user_strategy_registry import (
    clear_user_strategy_engine,
    get_user_dual_strategy_engines,
    get_user_strategy_engine,
)
from tests.test_multi_user_isolation import create_test_app, setup_user


def _open_ce_and_pe(session) -> tuple[str, str]:
    symbols = {}
    for side in ("CE", "PE"):
        _sid, _c, _s, entries = build_simulated_master(
            session,
            SimulatedMasterRequest(
                reference_spot=Decimal("25900"),
                strike_step=Decimal("50"),
                lot_size=65,
                expiry=date(2099, 1, 29),
                option_type=side,
            ),
        )
        symbols[side] = next(e for e in entries if e.is_atm).instrument_identifier
    update_portfolio_account(session, PortfolioAccountUpdate(total_capital=Decimal("500000.00")))
    for side, entry_px in (("CE", Decimal("150")), ("PE", Decimal("140"))):
        order = place_paper_order(session, PaperOrderRequest(
            client_order_id=f"so-test-buy-{side}",
            instrument_identifier=symbols[side],
            side="BUY",
            quantity=65,
            reference_price=entry_px,
            strategy_id=f"THREE_CANDLE_{side}",
        ))
        apply_paper_fill(session, order.order_id, PaperFillRequest(
            client_fill_id=f"so-test-fill-{side}", quantity=65, price=entry_px,
        ))
    return symbols["CE"], symbols["PE"]


def _set_live_ltp(symbol: str, price: str) -> None:
    candle_aggregator._last_ltp[symbol] = Decimal(price)
    candle_aggregator._last_tick_time[symbol] = datetime.now(timezone.utc)


def _start_algo(user_id: str, session) -> None:
    get_user_strategy_engine(user_id, session).setup.data_feed_valid = True
    for eng in get_user_dual_strategy_engines(user_id, session).values():
        eng.setup.data_feed_valid = True


def _algo_running(user_id: str, session) -> bool:
    engines = [get_user_strategy_engine(user_id, session), *get_user_dual_strategy_engines(user_id, session).values()]
    return any(e.setup.data_feed_valid for e in engines)


def test_emergency_stop_squares_off_all_positions_at_live_rate_and_stops_algo(monkeypatch):
    app, factory, engine = create_test_app(monkeypatch)
    client = TestClient(app, base_url="http://testserver")
    user, csrf = setup_user(client, "Square Off", "SQOFF1", "sq1@example.com")
    uid = user["id"]
    try:
        with factory() as session:
            session.info["user_id"] = uid
            ce, pe = _open_ce_and_pe(session)
            _start_algo(uid, session)
        _set_live_ltp(ce, "171.35")
        _set_live_ltp(pe, "118.60")

        resp = client.put("/api/v1/risk/emergency-stop", json={"active": True}, headers=csrf)
        assert resp.status_code == 200
        body = resp.json()
        assert body["emergency_stop"] is True
        report = body["square_off"]
        assert report["reason"] == "EMERGENCY_STOP"
        assert report["algo_stopped"] is True
        assert report["failed"] == []
        closed = {c["instrument_identifier"]: c for c in report["closed"]}
        assert closed[ce]["exit_price"] == "171.35"
        assert closed[pe]["exit_price"] == "118.60"
        assert closed[ce]["price_source"] == "LIVE_TICK"

        with factory() as session:
            session.info["user_id"] = uid
            assert session.scalar(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN")) is None
            sells = list(session.scalars(select(PaperOrderRecord).where(PaperOrderRecord.side == "SELL")))
            assert {o.exit_reason for o in sells} == {"EMERGENCY_STOP"}
            assert {o.status for o in sells} == {"FILLED"}
            assert not _algo_running(uid, session)

        # Notification exposed to the dashboard
        assert square_off.latest_risk_event(uid)["reason"] == "EMERGENCY_STOP"

        # Algo cannot be restarted while emergency stop is active
        start = client.post("/api/v1/strategy/automation/start", headers=csrf)
        assert start.status_code == 409
        assert "Emergency stop" in start.json()["detail"]
    finally:
        for sym in list(candle_aggregator._last_ltp):
            if sym.startswith("SIM:"):
                candle_aggregator._last_ltp.pop(sym, None)
                candle_aggregator._last_tick_time.pop(sym, None)
        clear_user_strategy_engine(uid)
        clear_user_broker_registry(uid)
        square_off.clear_user_risk_state(uid)
        engine.dispose()


def test_emergency_stop_without_positions_still_stops_algo(monkeypatch):
    app, factory, engine = create_test_app(monkeypatch)
    client = TestClient(app, base_url="http://testserver")
    user, csrf = setup_user(client, "No Pos", "SQOFF2", "sq2@example.com")
    uid = user["id"]
    try:
        with factory() as session:
            session.info["user_id"] = uid
            _start_algo(uid, session)
            assert _algo_running(uid, session)

        resp = client.put("/api/v1/risk/emergency-stop", json={"active": True}, headers=csrf)
        assert resp.status_code == 200
        report = resp.json()["square_off"]
        assert report["closed"] == [] and report["algo_stopped"] is True
        assert "no open positions" in report["message"].lower()

        with factory() as session:
            session.info["user_id"] = uid
            assert not _algo_running(uid, session)
    finally:
        clear_user_strategy_engine(uid)
        clear_user_broker_registry(uid)
        square_off.clear_user_risk_state(uid)
        engine.dispose()


def test_intraday_square_off_time_closes_everything_and_stops_running_algo(monkeypatch):
    app, factory, engine = create_test_app(monkeypatch)
    client = TestClient(app, base_url="http://testserver")
    user, csrf = setup_user(client, "Cutoff", "SQOFF3", "sq3@example.com")
    uid = user["id"]
    try:
        with factory() as session:
            session.info["user_id"] = uid
            update_risk_settings(session, RiskSettingsUpdate(square_off_time=time(15, 25)))
            ce, pe = _open_ce_and_pe(session)
            _start_algo(uid, session)
        _set_live_ltp(ce, "160.10")
        _set_live_ltp(pe, "131.45")

        # 15:24 IST -> nothing happens
        before = datetime(2026, 12, 8, 9, 54, tzinfo=timezone.utc)
        assert [r for u, r in square_off.run_intraday_square_off_check(now=before) if u == uid] == []
        with factory() as session:
            session.info["user_id"] = uid
            assert _algo_running(uid, session)

        # 15:25 IST -> mandatory square-off of all positions + algo stop
        at_cutoff = datetime(2026, 12, 8, 9, 55, tzinfo=timezone.utc)
        results = [r for u, r in square_off.run_intraday_square_off_check(now=at_cutoff) if u == uid]
        assert len(results) == 1
        report = results[0]
        assert report.reason == "INTRADAY_SQUARE_OFF"
        assert {c.instrument_identifier: c.exit_price for c in report.closed} == {ce: "160.10", pe: "131.45"}

        with factory() as session:
            session.info["user_id"] = uid
            assert session.scalar(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN")) is None
            assert not _algo_running(uid, session)

        status = client.get("/api/v1/strategy/automation/status").json()
        assert status["risk_event"]["reason"] == "INTRADAY_SQUARE_OFF"

        # Stopped algo is not processed again
        square_off._INTRADAY_LAST_ATTEMPT.pop(uid, None)
        assert [r for u, r in square_off.run_intraday_square_off_check(now=at_cutoff) if u == uid] == []
    finally:
        for sym in list(candle_aggregator._last_ltp):
            if sym.startswith("SIM:"):
                candle_aggregator._last_ltp.pop(sym, None)
                candle_aggregator._last_tick_time.pop(sym, None)
        clear_user_strategy_engine(uid)
        clear_user_broker_registry(uid)
        square_off.clear_user_risk_state(uid)
        engine.dispose()


def test_algo_start_blocked_after_square_off_time(monkeypatch):
    app, factory, engine = create_test_app(monkeypatch)
    client = TestClient(app, base_url="http://testserver")
    user, csrf = setup_user(client, "Late", "SQOFF4", "sq4@example.com")
    uid = user["id"]
    try:
        monkeypatch.setattr(square_off, "intraday_square_off_window_closed", lambda db, now=None: True)
        start = client.post("/api/v1/strategy/automation/start", headers=csrf)
        assert start.status_code == 409
        assert "square-off time" in start.json()["detail"]
    finally:
        clear_user_strategy_engine(uid)
        clear_user_broker_registry(uid)
        engine.dispose()


def test_watchdog_stops_algo_still_running_while_emergency_stop_active(monkeypatch):
    app, factory, engine = create_test_app(monkeypatch)
    client = TestClient(app, base_url="http://testserver")
    user, csrf = setup_user(client, "Stale", "SQOFF5", "sq5@example.com")
    uid = user["id"]
    try:
        from app.risk.service import set_emergency_stop

        with factory() as session:
            session.info["user_id"] = uid
            set_emergency_stop(session, True)  # flag set without the square-off (old behaviour)
            _start_algo(uid, session)
        before_cutoff = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)  # 10:30 IST
        results = [r for u, r in square_off.run_intraday_square_off_check(now=before_cutoff) if u == uid]
        assert len(results) == 1 and results[0].reason == "EMERGENCY_STOP"
        with factory() as session:
            session.info["user_id"] = uid
            assert not _algo_running(uid, session)
        assert client.get("/api/v1/strategy/automation/status").json()["automation"] != "active"
    finally:
        clear_user_strategy_engine(uid)
        clear_user_broker_registry(uid)
        square_off.clear_user_risk_state(uid)
        engine.dispose()


def _relogin(client, client_id: str) -> dict:
    login = client.post("/api/v1/auth/login", json={"client_id": client_id, "password": "Strong-Password-123!"})
    assert login.status_code == 200
    return {"X-CSRF-Token": client.cookies.get("nifty_csrf", "")}


def _simulate_server_restart(uid: str) -> None:
    """Drop every in-memory engine, as a backend restart would."""
    clear_user_strategy_engine(uid, force=True)


def test_paused_algo_stays_paused_after_sign_out_sign_in_and_restart(monkeypatch):
    from app.strategy.algo_state import set_algo_running

    app, factory, engine = create_test_app(monkeypatch)
    client = TestClient(app, base_url="http://testserver")
    user, csrf = setup_user(client, "Manual Start", "SQOFF6", "sq6@example.com")
    uid = user["id"]
    try:
        with factory() as session:
            session.info["user_id"] = uid
            _start_algo(uid, session)
            set_algo_running(uid, True, session)
            # Persist running setups exactly like a live session (stale data_feed_valid=True rows)
            from app.strategy.three_candle_service import persist_strategy_setup
            persist_strategy_setup(session, get_user_strategy_engine(uid, session).setup)
            for eng in get_user_dual_strategy_engines(uid, session).values():
                persist_strategy_setup(session, eng.setup)

        # User pauses the algo
        assert client.post("/api/v1/strategy/automation/stop", headers=csrf).status_code == 200
        assert client.get("/api/v1/strategy/automation/status").json()["automation"] != "active"

        assert client.post("/api/v1/auth/logout", headers=csrf).status_code == 200
        csrf = _relogin(client, "SQOFF6")
        assert client.get("/api/v1/strategy/automation/status").json()["automation"] != "active"
        with factory() as session:
            session.info["user_id"] = uid
            assert not _algo_running(uid, session)

        # Server restart does not start it either
        _simulate_server_restart(uid)
        assert client.get("/api/v1/strategy/automation/status").json()["automation"] != "active"
        with factory() as session:
            session.info["user_id"] = uid
            assert not _algo_running(uid, session)

        # Strategy reset must not start it
        assert client.post("/api/v1/strategy/three-candle/reset", headers=csrf).status_code == 200
        assert client.get("/api/v1/strategy/automation/status").json()["automation"] != "active"
    finally:
        clear_user_strategy_engine(uid, force=True)
        clear_user_broker_registry(uid)
        square_off.clear_user_risk_state(uid)
        engine.dispose()


def test_running_algo_keeps_running_through_sign_out_sign_in_and_restart(monkeypatch):
    from app.strategy.algo_state import is_algo_running, set_algo_running

    app, factory, engine = create_test_app(monkeypatch)
    client = TestClient(app, base_url="http://testserver")
    user, csrf = setup_user(client, "Keep Running", "SQOFF7", "sq7@example.com")
    uid = user["id"]
    try:
        with factory() as session:
            session.info["user_id"] = uid
            _start_algo(uid, session)
            set_algo_running(uid, True, session, ce_strike=25950, pe_strike=25600, ce_lots=1, pe_lots=1)

        # Sign out: engines stay in memory and keep receiving ticks
        assert client.post("/api/v1/auth/logout", headers=csrf).status_code == 200
        from app.strategy import user_strategy_registry as reg
        assert uid in reg._user_strategy_engines
        assert reg._user_strategy_engines[uid].setup.data_feed_valid is True
        assert uid in [u for u, _, _ in reg.get_active_dual_engine_contexts()]

        # Sign in again: still running
        csrf = _relogin(client, "SQOFF7")
        assert client.get("/api/v1/strategy/automation/status").json()["automation"] == "active"

        # Backend restart: running state restored from DB
        _simulate_server_restart(uid)
        assert client.get("/api/v1/strategy/automation/status").json()["automation"] == "active"
        with factory() as session:
            session.info["user_id"] = uid
            assert _algo_running(uid, session)

        # Pause -> stays paused
        assert client.post("/api/v1/strategy/automation/stop", headers=csrf).status_code == 200
        assert is_algo_running(uid) is False
        assert client.get("/api/v1/strategy/automation/status").json()["automation"] != "active"
    finally:
        clear_user_strategy_engine(uid, force=True)
        clear_user_broker_registry(uid)
        square_off.clear_user_risk_state(uid)
        engine.dispose()


def test_emergency_stop_turns_persisted_algo_switch_off(monkeypatch):
    from app.strategy.algo_state import is_algo_running, set_algo_running

    app, factory, engine = create_test_app(monkeypatch)
    client = TestClient(app, base_url="http://testserver")
    user, csrf = setup_user(client, "Switch Off", "SQOFF8", "sq8@example.com")
    uid = user["id"]
    try:
        with factory() as session:
            session.info["user_id"] = uid
            _start_algo(uid, session)
            set_algo_running(uid, True, session)
        assert client.put("/api/v1/risk/emergency-stop", json={"active": True}, headers=csrf).status_code == 200
        assert is_algo_running(uid) is False
        _simulate_server_restart(uid)
        assert client.get("/api/v1/strategy/automation/status").json()["automation"] != "active"
    finally:
        clear_user_strategy_engine(uid, force=True)
        clear_user_broker_registry(uid)
        square_off.clear_user_risk_state(uid)
        engine.dispose()


def _feed_state(monkeypatch, *, token_px=None, token_age=None, symbol_px=None, index_fresh=True):
    """Feed state like 15:29 on 17 Dec: a stale price under the contract name, the NIFTY index ticking."""
    from datetime import timedelta

    from app.market_data.angel_one_feed import angel_one_feed
    from app.options.live_market_service import live_option_service

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(angel_one_feed, "last_ltp", {})
    monkeypatch.setattr(angel_one_feed, "last_tick_at_by_token", {})
    monkeypatch.setattr(angel_one_feed, "last_tick_at", now if index_fresh else None)
    monkeypatch.setattr(live_option_service, "get_instrument_by_symbol",
                        lambda sym: {"symbol": sym, "token": "777001"} if sym == "NIFTY22DEC2625750CE" else None)
    angel_one_feed.last_ltp["26000"] = Decimal("25700")
    if symbol_px is not None:
        angel_one_feed.last_ltp["NIFTY22DEC2625750CE"] = Decimal(symbol_px)  # old REST quote
    if token_px is not None:
        angel_one_feed.last_ltp["777001"] = Decimal(token_px)
        angel_one_feed.last_tick_at_by_token["777001"] = now - timedelta(seconds=token_age or 0)
    candle_aggregator._last_ltp.pop("NIFTY22DEC2625750CE", None)
    candle_aggregator._last_tick_time.pop("NIFTY22DEC2625750CE", None)


def test_square_off_uses_the_contracts_own_fresh_tick_not_a_stale_named_price(monkeypatch):
    _feed_state(monkeypatch, token_px="115.25", token_age=1, symbol_px="89.65")
    px, source = square_off.resolve_strict_live_exit_price("NIFTY22DEC2625750CE", None, None)
    assert (px, source) == (Decimal("115.25"), "LIVE_FEED")


def test_square_off_never_treats_a_stale_named_price_as_live(monkeypatch):
    # Only the old 89.65 under the contract name; the NIFTY index tick is fresh. Before the fix this
    # returned 89.65 as "LIVE_FEED". Now it is not a live price at all.
    _feed_state(monkeypatch, symbol_px="89.65")
    px, source = square_off.resolve_strict_live_exit_price("NIFTY22DEC2625750CE", None, None)
    assert px is None and source == "UNAVAILABLE"


def test_square_off_asks_angel_one_when_the_contract_tick_is_old(monkeypatch):
    from app.broker.base import BrokerType
    from app.broker.registry import get_user_broker_registry

    _feed_state(monkeypatch, token_px="89.65", token_age=600, symbol_px="89.65")
    reg = get_user_broker_registry("sq-ltp-user")
    adapter = reg.get_adapter(BrokerType.ANGEL_ONE)
    monkeypatch.setattr(adapter, "_connected", True)
    monkeypatch.setattr(adapter, "_live_authenticated", True)
    monkeypatch.setattr(adapter, "fetch_quote", lambda **kw: {"data": {"fetched": [{"ltp": 115.25}]}})
    try:
        px, source = square_off.resolve_strict_live_exit_price("NIFTY22DEC2625750CE", "sq-ltp-user", None)
    finally:
        clear_user_broker_registry("sq-ltp-user")
    assert (px, source) == (Decimal("115.25"), "ANGEL_ONE_LTP")


def test_paper_exit_price_also_ignores_stale_named_price(monkeypatch):
    from app.execution.paper_bridge import resolve_live_option_price

    _feed_state(monkeypatch, token_px="115.25", token_age=1, symbol_px="89.65")
    px, _ = resolve_live_option_price("NIFTY22DEC2625750CE")
    assert px == Decimal("115.25")
