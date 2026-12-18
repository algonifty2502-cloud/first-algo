"""CE / PE on-off switches: the algo trades only the legs the user has switched ON."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth.models import UserRecord
from app.db import Base
from app.strategy.three_candle_engine import ThreeCandleState

CE_SYM, PE_SYM = "NIFTY15DEC2625900CE", "NIFTY15DEC2625600PE"
CE_TOK, PE_TOK = "990101", "990102"

T_C1 = datetime(2026, 12, 7, 3, 46, 0, tzinfo=timezone.utc)
T_C2 = datetime(2026, 12, 7, 3, 51, 0, tzinfo=timezone.utc)
T_C3 = datetime(2026, 12, 7, 3, 55, 1, tzinfo=timezone.utc)

LEGS = {
    "CE": (CE_TOK, ("150.00", "152.00", "145.00", "146.00"), ("144.00", "150.00", "143.00", "149.00"), "150.50"),
    "PE": (PE_TOK, ("120.00", "122.00", "115.00", "116.00"), ("114.00", "119.00", "113.00", "118.00"), "119.50"),
}


@pytest.fixture()
def dual_user(monkeypatch):
    import app.db as app_db
    import app.execution.paper_bridge as paper_bridge
    from app.market_data.candle_aggregator import candle_aggregator
    from app.options.live_market_service import live_option_service
    from app.strategy import algo_state
    from app.strategy.user_strategy_registry import bind_user_dual_contracts, clear_user_strategy_engine

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    monkeypatch.setattr(app_db, "SessionLocal", factory)
    monkeypatch.setattr(paper_bridge, "SessionLocal", factory)
    monkeypatch.setattr(paper_bridge, "square_off_due", lambda *_: False)
    monkeypatch.setattr("app.market_data.candle_aggregator.SessionLocal", factory)

    info = {
        CE_SYM: {"symbol": CE_SYM, "token": CE_TOK, "strike": 25900.0, "expiry_date": "2026-12-15"},
        PE_SYM: {"symbol": PE_SYM, "token": PE_TOK, "strike": 25600.0, "expiry_date": "2026-12-15"},
    }
    monkeypatch.setattr(live_option_service, "find_nearest_contract",
                        lambda strike, expiry, t: info[CE_SYM if t == "CE" else PE_SYM])
    monkeypatch.setattr(live_option_service, "get_instrument_by_token",
                        lambda tok: next((v for v in info.values() if v["token"] == str(tok)), None))
    monkeypatch.setattr(live_option_service, "get_instrument_by_symbol", lambda sym: info.get(sym))

    user_id = "sides-test-user"
    for sym in (CE_SYM, PE_SYM):
        candle_aggregator._incomplete_bars.pop(sym, None)
    with factory() as session:
        session.add(UserRecord(id=user_id, client_id="SIDES1", email="sides@example.com",
                               full_name="Sides User", password_hash="hashed"))
        session.commit()
        session.info["user_id"] = user_id
        bind_user_dual_contracts(user_id=user_id, db=session, ce_strike=25900, pe_strike=25600,
                                 expiry="2026-12-15", ce_lots=1, pe_lots=1, activate=True)
        algo_state.set_algo_running(user_id, True, session)
    try:
        yield user_id, factory
    finally:
        clear_user_strategy_engine(user_id, force=True)
        algo_state._SIDES_CACHE.pop(user_id, None)
        algo_state._RUNNING_CACHE.pop(user_id, None)
        for sym in (CE_SYM, PE_SYM):
            candle_aggregator._incomplete_bars.pop(sym, None)
            candle_aggregator._last_ltp.pop(sym, None)
        engine.dispose()


def _tick(tok: str, px: str, ts: datetime) -> None:
    from app.market_data.angel_one_feed import LiveTick
    from app.market_data.routes import _strategy_tick_dispatcher

    p = Decimal(px)
    _strategy_tick_dispatcher(LiveTick(token=tok, exchange_type=2, last_traded_price=p,
                                       best_bid=p - Decimal("0.10"), best_ask=p, exchange_timestamp=ts))


def _run_setup(side: str, shift: timedelta = timedelta(0)) -> None:
    """C1 red, C2 breaks C1 low and closes green, C3 breaks C2 high."""
    tok, c1, c2, breakout = LEGS[side]
    for i, px in enumerate(c1):
        _tick(tok, px, T_C1 + shift + timedelta(seconds=i * 10))
    for i, px in enumerate(c2):
        _tick(tok, px, T_C2 + shift + timedelta(seconds=i * 10))
    _tick(tok, breakout, T_C3 + shift)


def _open_symbols(factory, user_id) -> set[str]:
    from app.execution.models import PaperPositionRecord

    with factory() as session:
        session.info["user_id"] = user_id
        return {p.instrument_identifier for p in session.scalars(
            select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN"))}


def _db(factory, user_id):
    session = factory()
    session.info["user_id"] = user_id
    return session


def test_default_is_both_legs_on(dual_user):
    from app.strategy.algo_state import enabled_sides

    user_id, _ = dual_user
    assert enabled_sides(user_id) == {"CE": True, "PE": True}
    assert enabled_sides(None) == {"CE": True, "PE": True}


def test_at_least_one_leg_must_stay_on(dual_user):
    from app.strategy.algo_state import set_enabled_sides
    from app.strategy.routes import AutomationSidesRequest, AutomationStartRequest, set_automation_sides, start_automation

    user_id, factory = dual_user
    with pytest.raises(ValueError):
        set_enabled_sides(user_id, False, False)
    with _db(factory, user_id) as session:
        with pytest.raises(HTTPException) as exc:
            set_automation_sides(AutomationSidesRequest(ce_enabled=False, pe_enabled=False), session)
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            start_automation(AutomationStartRequest(ce_enabled=False, pe_enabled=False), session)
        assert exc.value.status_code == 400


def test_ce_only_trades_ce_and_never_pe(dual_user):
    from app.strategy.algo_state import set_enabled_sides
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, factory = dual_user
    set_enabled_sides(user_id, True, False)
    _run_setup("CE")
    _run_setup("PE")
    dual = get_user_dual_strategy_engines(user_id)
    assert dual["CE"].setup.state == ThreeCandleState.POSITION_OPEN
    assert dual["PE"].setup.state == ThreeCandleState.IDLE  # PE engine never even saw a candle
    assert _open_symbols(factory, user_id) == {CE_SYM}


def test_pe_only_trades_pe_and_never_ce(dual_user):
    from app.strategy.algo_state import set_enabled_sides
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, factory = dual_user
    set_enabled_sides(user_id, False, True)
    _run_setup("CE")
    _run_setup("PE")
    dual = get_user_dual_strategy_engines(user_id)
    assert dual["PE"].setup.state == ThreeCandleState.POSITION_OPEN
    assert dual["CE"].setup.state == ThreeCandleState.IDLE
    assert _open_symbols(factory, user_id) == {PE_SYM}


def test_both_on_works_as_before(dual_user):
    user_id, factory = dual_user
    _run_setup("CE")
    _run_setup("PE")
    assert _open_symbols(factory, user_id) == {CE_SYM, PE_SYM}


def test_switching_off_mid_run_keeps_open_position_protected(dual_user):
    from app.strategy.routes import AutomationSidesRequest, set_automation_sides
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, factory = dual_user
    _run_setup("CE")
    _run_setup("PE")
    with _db(factory, user_id) as session:
        res = set_automation_sides(AutomationSidesRequest(ce_enabled=True, pe_enabled=False), session)
    assert res["enabled_sides"] == {"CE": True, "PE": False}

    dual = get_user_dual_strategy_engines(user_id)
    assert dual["PE"].setup.state == ThreeCandleState.POSITION_OPEN  # not closed by the switch
    # PE stop loss still fires while PE is OFF (112.00 < SL 112.50 = C2 low 113.00 - 0.50).
    _tick(PE_TOK, "112.00", T_C3 + timedelta(seconds=5))
    assert dual["PE"].setup.state == ThreeCandleState.POSITION_CLOSED
    assert _open_symbols(factory, user_id) == {CE_SYM}

    # A brand-new PE setup later in the day is ignored while PE is OFF.
    _run_setup("PE", shift=timedelta(minutes=30))
    assert dual["PE"].setup.state == ThreeCandleState.POSITION_CLOSED
    assert _open_symbols(factory, user_id) == {CE_SYM}


def test_switching_on_mid_run_starts_fresh(dual_user):
    from app.strategy.algo_state import set_enabled_sides
    from app.strategy.routes import AutomationSidesRequest, set_automation_sides
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, factory = dual_user
    dual = get_user_dual_strategy_engines(user_id)
    # Half-formed PE setup while PE is ON ...
    tok, c1, c2, _ = LEGS["PE"]
    for i, px in enumerate(c1):
        _tick(tok, px, T_C1 + timedelta(seconds=i * 10))
    _tick(tok, c2[0], T_C2)
    assert dual["PE"].setup.state not in (ThreeCandleState.IDLE,)
    # ... switched OFF and back ON: the old half setup is dropped, nothing acts on stale candles.
    with _db(factory, user_id) as session:
        set_automation_sides(AutomationSidesRequest(ce_enabled=True, pe_enabled=False), session)
        assert dual["PE"].setup.state == ThreeCandleState.INVALIDATED
        set_automation_sides(AutomationSidesRequest(ce_enabled=True, pe_enabled=True), session)
    assert dual["PE"].setup.data_feed_valid is True
    _tick(tok, "125.00", T_C3)  # would have been a C3 breakout of the dropped setup
    assert _open_symbols(factory, user_id) == set()

    # A complete new setup after switching ON trades normally.
    _run_setup("PE", shift=timedelta(minutes=30))
    assert _open_symbols(factory, user_id) == {PE_SYM}
    set_enabled_sides(user_id, True, True)


def test_switches_persist_across_restart(dual_user):
    from app.strategy import algo_state

    user_id, factory = dual_user
    algo_state.set_enabled_sides(user_id, False, True)
    algo_state._SIDES_CACHE.clear()  # server restart: memory gone, database remains
    with _db(factory, user_id) as session:
        assert algo_state.enabled_sides(user_id, session) == {"CE": False, "PE": True}
        rec = session.scalar(select(algo_state.AlgoRunStateRecord))
        assert rec.ce_enabled is False and rec.pe_enabled is True
