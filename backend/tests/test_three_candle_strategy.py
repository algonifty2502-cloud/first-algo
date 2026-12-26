from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.auth.models import UserRecord
from app.db import Base
from app.strategy.models import StrategySetupRecord
from app.strategy.three_candle_engine import (
    CandleData,
    ThreeCandleSetup,
    ThreeCandleState,
    ThreeCandleStrategyEngine,
)
from app.strategy.three_candle_service import (
    persist_strategy_setup,
    recover_active_strategy_engine,
)


@pytest.fixture
def db_session():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_01_valid_setup_generates_entry():
    """TEST 1: Valid setup generates buy signal."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    # C1: Completed Red Candle (High: 24520, Low: 24450, Open: 24500, Close: 24460)
    c1 = CandleData(
        open=Decimal("24500"),
        high=Decimal("24520"),
        low=Decimal("24450"),
        close=Decimal("24460"),
        timestamp=t0,
        volume=1000,
    )
    engine.process_candle(c1)
    assert engine.setup.state == ThreeCandleState.WAITING_FOR_SECOND_CANDLE
    assert engine.setup.c1.high == Decimal("24520")
    assert engine.setup.c1.low == Decimal("24450")

    # C2: Live tick breaks C1 Low
    t1 = t0 + timedelta(minutes=5)
    engine.process_tick(Decimal("24440"), t1 + timedelta(seconds=30))
    assert engine.setup.c2_low_broken is True

    # C2 completes: Closes Green, Never broke C1 High
    c2 = CandleData(
        open=Decimal("24445"),
        high=Decimal("24510"),  # <= 24520
        low=Decimal("24440"),   # < 24450
        close=Decimal("24490"), # > 24445 (Green)
        timestamp=t1,
        volume=1200,
    )
    engine.process_candle(c2)
    assert engine.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert engine.setup.entry_trigger_level == Decimal("24510")
    assert engine.setup.stop_loss_level == Decimal("24439.50")  # C2 low 24440 - 0.50 buffer

    # C3: Live tick strictly breaks C2 High
    t2 = t1 + timedelta(minutes=5)
    engine.process_tick(Decimal("24511"), t2 + timedelta(seconds=15))
    assert engine.setup.state == ThreeCandleState.ENTRY_TRIGGERED
    assert engine.setup.c3_breakout_triggered is True


def test_02_invalid_high_breach_during_c2():
    """TEST 2: Second candle breaching C1 High intrabar invalidates setup immediately."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    # C1: Red candle (High: 24520, Low: 24450)
    c1 = CandleData(
        open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0
    )
    engine.process_candle(c1)

    t1 = t0 + timedelta(minutes=5)
    # Intrabar tick breaches C1 High
    engine.process_tick(Decimal("24520.50"), t1 + timedelta(seconds=10))

    assert engine.setup.state == ThreeCandleState.INVALIDATED
    assert engine.setup.c2_high_breached is True
    assert "breached first candle high" in engine.setup.status_message

    # Even if C2 later closes green and below C1 High, setup remains INVALID
    c2 = CandleData(
        open=Decimal("24440"), high=Decimal("24520.50"), low=Decimal("24430"), close=Decimal("24480"), timestamp=t1
    )
    engine.process_candle(c2)
    assert engine.setup.state == ThreeCandleState.INVALIDATED


def test_03_invalid_red_candle_2():
    """TEST 3: Candle 2 closing red invalidates setup."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    c1 = CandleData(
        open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0
    )
    engine.process_candle(c1)

    t1 = t0 + timedelta(minutes=5)
    c2 = CandleData(
        open=Decimal("24460"), high=Decimal("24480"), low=Decimal("24430"), close=Decimal("24440"), timestamp=t1 # RED
    )
    engine.process_candle(c2)
    assert engine.history[-1].state == ThreeCandleState.INVALIDATED
    assert "Must close green" in engine.history[-1].invalidation_reason
    # The red Candle 2 becomes the next setup's Candle 1.
    assert engine.setup.state == ThreeCandleState.WAITING_FOR_SECOND_CANDLE
    assert engine.setup.c1 is c2


def test_04_no_low_break_on_c2():
    """TEST 4: Candle 2 failing to break C1 Low invalidates setup."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    c1 = CandleData(
        open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0
    )
    engine.process_candle(c1)

    t1 = t0 + timedelta(minutes=5)
    # Low is 24455 (>= 24450, does not break C1 Low)
    c2 = CandleData(
        open=Decimal("24460"), high=Decimal("24500"), low=Decimal("24455"), close=Decimal("24490"), timestamp=t1
    )
    engine.process_candle(c2)
    assert engine.setup.state == ThreeCandleState.INVALIDATED
    assert "failed to break Candle 1 low" in engine.setup.invalidation_reason


def test_05_touch_only_does_not_trigger_c3_breakout():
    """TEST 5: Mere touch of C2 High does not trigger breakout."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    c1 = CandleData(
        open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0
    )
    engine.process_candle(c1)

    t1 = t0 + timedelta(minutes=5)
    c2 = CandleData(
        open=Decimal("24440"), high=Decimal("24510"), low=Decimal("24430"), close=Decimal("24490"), timestamp=t1
    )
    engine.process_candle(c2)
    assert engine.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT

    t2 = t1 + timedelta(minutes=5)
    # Exact touch of C2 High (24510 == 24510)
    engine.process_tick(Decimal("24510.00"), t2 + timedelta(seconds=20))
    assert engine.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert engine.setup.c3_breakout_triggered is False


def test_06_valid_intrabar_breakout():
    """TEST 6: Intrabar tick strictly greater than C2 High triggers immediate entry."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    c1 = CandleData(
        open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0
    )
    engine.process_candle(c1)

    t1 = t0 + timedelta(minutes=5)
    c2 = CandleData(
        open=Decimal("24440"), high=Decimal("24510"), low=Decimal("24430"), close=Decimal("24490"), timestamp=t1
    )
    engine.process_candle(c2)

    t2 = t1 + timedelta(minutes=5)
    # Strictly exceeds C2 High
    engine.process_tick(Decimal("24510.05"), t2 + timedelta(seconds=5))
    assert engine.setup.state == ThreeCandleState.ENTRY_TRIGGERED
    assert engine.setup.c3_breakout_triggered is True


def test_07_stop_loss_on_underlying():
    """TEST 7: The price touching the stop loss (C2 low - 0.50) triggers the exit at once."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    c1 = CandleData(
        open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0
    )
    engine.process_candle(c1)

    t1 = t0 + timedelta(minutes=5)
    c2 = CandleData(
        open=Decimal("24440"), high=Decimal("24510"), low=Decimal("24430"), close=Decimal("24490"), timestamp=t1
    )
    engine.process_candle(c2)

    # Position is opened
    engine.record_entry_fill(fill_price=Decimal("125.50"), quantity=25)
    assert engine.setup.state == ThreeCandleState.POSITION_OPEN
    assert engine.setup.stop_loss_level == Decimal("24429.50")  # C2 low 24430 - 0.50 buffer

    # C2 low itself and one step above the SL: the position stays open
    engine.process_tick(Decimal("24430.00"), t1 + timedelta(minutes=8))
    engine.process_tick(Decimal("24429.55"), t1 + timedelta(minutes=8))
    assert engine.setup.state == ThreeCandleState.POSITION_OPEN
    engine.process_tick(Decimal("24429.50"), t1 + timedelta(minutes=8))
    assert engine.setup.state == ThreeCandleState.STOP_LOSS_TRIGGERED


def test_08_data_disconnection_during_c2():
    """TEST 8: Data disconnection during setup formation marks setup unverified/invalid."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    c1 = CandleData(
        open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0
    )
    engine.process_candle(c1)
    assert engine.setup.state == ThreeCandleState.WAITING_FOR_SECOND_CANDLE

    # Feed disconnected
    engine.set_data_feed_status(False)
    assert engine.setup.state == ThreeCandleState.INVALIDATED
    assert "disconnected" in engine.setup.invalidation_reason.lower()


def test_09_duplicate_ticks_above_c2_high():
    """TEST 9: Multiple duplicate ticks above C2 High generate only a single entry signal."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    c1 = CandleData(
        open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0
    )
    engine.process_candle(c1)

    t1 = t0 + timedelta(minutes=5)
    c2 = CandleData(
        open=Decimal("24440"), high=Decimal("24510"), low=Decimal("24430"), close=Decimal("24490"), timestamp=t1
    )
    engine.process_candle(c2)

    t2 = t1 + timedelta(minutes=5)
    # Consecutive ticks above breakout level
    engine.process_tick(Decimal("24512"), t2 + timedelta(seconds=1))
    assert engine.setup.state == ThreeCandleState.ENTRY_TRIGGERED

    # Additional ticks do not re-trigger or change state
    engine.process_tick(Decimal("24515"), t2 + timedelta(seconds=2))
    engine.process_tick(Decimal("24520"), t2 + timedelta(seconds=3))
    assert engine.setup.state == ThreeCandleState.ENTRY_TRIGGERED


def test_10_broker_rejection_and_order_flow():
    """TEST 10: State engine handles pending orders and execution life cycle."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    engine.setup.state = ThreeCandleState.ENTRY_TRIGGERED

    # Order submitted
    engine.record_entry_order_submitted("ORD_12345")
    assert engine.setup.state == ThreeCandleState.ORDER_PENDING
    assert engine.setup.order_id == "ORD_12345"

    # Fill confirmed
    engine.record_entry_fill(fill_price=Decimal("130.00"), quantity=25)
    assert engine.setup.state == ThreeCandleState.POSITION_OPEN
    assert engine.setup.has_active_position is True

    # Exit order submitted
    engine.record_exit_order_submitted("EXIT_98765")
    assert engine.setup.state == ThreeCandleState.EXIT_ORDER_PENDING

    # Exit filled
    engine.record_exit_fill(exit_fill_price=Decimal("117.00"))
    assert engine.setup.state == ThreeCandleState.POSITION_CLOSED
    assert engine.setup.has_active_position is False


def test_11_backend_restart_recovery(db_session: Session):
    """TEST 11: Backend restart recovery restores active setup without losing levels or duplicate orders."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    c1 = CandleData(
        open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0
    )
    engine.process_candle(c1)

    t1 = t0 + timedelta(minutes=5)
    c2 = CandleData(
        open=Decimal("24440"), high=Decimal("24510"), low=Decimal("24430"), close=Decimal("24490"), timestamp=t1
    )
    engine.process_candle(c2)
    engine.set_selected_contract("NIFTY26DEC24500CE")

    # Persist active state to database
    persist_strategy_setup(db_session, engine.setup)

    # Simulate backend restart: create brand new engine and recover from database
    recovered_engine = recover_active_strategy_engine(db_session, instrument_id="NIFTY")

    assert recovered_engine.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert recovered_engine.setup.entry_trigger_level == Decimal("24510")
    assert recovered_engine.setup.stop_loss_level == Decimal("24429.50")
    assert recovered_engine.setup.c1.high == Decimal("24520")
    assert recovered_engine.setup.c2.low == Decimal("24430")
    assert recovered_engine.setup.selected_contract_id == "NIFTY26DEC24500CE"
    assert recovered_engine.setup.c2_range == Decimal("80")  # 24510 - 24430
    assert recovered_engine.setup.target_points == Decimal("64.00")  # 80 * 0.80
    assert recovered_engine.setup.target_level == Decimal("24574.00")  # 24510 + 64


def test_12_dynamic_target_and_sl_calculation():
    """TEST 12: SL is strictly C2 Low, Target is dynamically (C2_HIGH - C2_LOW) * 80%."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    # C1: Bearish candle (H: 25000, L: 24900, O: 24980, C: 24920)
    c1 = CandleData(open=Decimal("24980"), high=Decimal("25000"), low=Decimal("24900"), close=Decimal("24920"), timestamp=t0)
    engine.process_candle(c1)

    t1 = t0 + timedelta(minutes=5)
    # C2: Breaks C1 Low (24880 < 24900), Never breaks C1 High (24960 <= 25000), Closes green (24950 > 24890)
    # C2 High: 24960, C2 Low: 24880 => Range = 80 pts
    # Target points: 80 * 0.80 = 64 pts
    # Target level: 24960 + 64 = 25024
    c2 = CandleData(open=Decimal("24890"), high=Decimal("24960"), low=Decimal("24880"), close=Decimal("24950"), timestamp=t1)
    engine.process_candle(c2)

    assert engine.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert engine.setup.stop_loss_level == Decimal("24879.50")  # C2 Low - 0.50 buffer
    assert engine.setup.c2_range == Decimal("80")
    assert engine.setup.target_points == Decimal("64.00")
    assert engine.setup.target_level == Decimal("25024.00")

    # Intrabar breakout above C2 High (24960)
    t2 = t1 + timedelta(minutes=5)
    engine.process_tick(Decimal("24960.50"), t2 + timedelta(seconds=10))
    assert engine.setup.state == ThreeCandleState.ENTRY_TRIGGERED

    # Entry filled -> Position Open
    engine.record_entry_fill(fill_price=Decimal("150.00"), quantity=25)
    assert engine.setup.state == ThreeCandleState.POSITION_OPEN

    # Live tick reaches target level (25024)
    engine.process_tick(Decimal("25024.50"), t2 + timedelta(minutes=2))
    assert engine.setup.state == ThreeCandleState.TARGET_TRIGGERED
    assert "80%" in engine.setup.status_message


def test_13_simultaneous_ce_pe_live_ticks_buy_and_immediate_sl_exit(monkeypatch):
    """TEST 13: Dual CE & PE strategy monitoring executes simultaneous BUYs and immediate SL exits."""
    from datetime import date
    from sqlalchemy import select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    import app.db as app_db
    import app.execution.paper_bridge as paper_bridge
    from app.execution.models import PaperOrderRecord, PaperPositionRecord
    from app.market_data.angel_one_feed import LiveTick
    from app.market_data.candle_aggregator import candle_aggregator
    from app.market_data.routes import _strategy_tick_dispatcher
    from app.options.live_market_service import live_option_service
    from app.options.models import OptionContractRecord
    from app.strategy.user_strategy_registry import (
        bind_user_dual_contracts,
        clear_user_strategy_engine,
        get_user_dual_strategy_engines,
    )

    test_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(test_engine)
    factory = sessionmaker(bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False)

    monkeypatch.setattr(app_db, "SessionLocal", factory)
    monkeypatch.setattr(paper_bridge, "SessionLocal", factory)
    monkeypatch.setattr(paper_bridge, "square_off_due", lambda *_: False)
    monkeypatch.setattr("app.market_data.candle_aggregator.SessionLocal", factory)

    user_id = "dual-ce-pe-test-user"
    ce_sym = "NIFTY15DEC2625900CE"
    pe_sym = "NIFTY15DEC2625600PE"
    ce_tok = "990001"
    pe_tok = "990002"

    # Mock live option resolution to deterministic CE and PE contracts
    def _mock_find_nearest(strike, expiry, opt_type):
        if opt_type == "CE":
            return {"symbol": ce_sym, "token": ce_tok, "strike": 25900.0, "expiry_date": "2026-12-15"}
        return {"symbol": pe_sym, "token": pe_tok, "strike": 25600.0, "expiry_date": "2026-12-15"}

    def _mock_by_token(tok):
        if str(tok) == ce_tok:
            return {"symbol": ce_sym, "token": ce_tok, "strike": 25900.0, "expiry_date": "2026-12-15"}
        if str(tok) == pe_tok:
            return {"symbol": pe_sym, "token": pe_tok, "strike": 25600.0, "expiry_date": "2026-12-15"}
        return None

    def _mock_by_symbol(sym):
        if sym == ce_sym:
            return {"symbol": ce_sym, "token": ce_tok, "strike": 25900.0, "expiry_date": "2026-12-15"}
        if sym == pe_sym:
            return {"symbol": pe_sym, "token": pe_tok, "strike": 25600.0, "expiry_date": "2026-12-15"}
        return None

    monkeypatch.setattr(live_option_service, "find_nearest_contract", _mock_find_nearest)
    monkeypatch.setattr(live_option_service, "get_instrument_by_token", _mock_by_token)
    monkeypatch.setattr(live_option_service, "get_instrument_by_symbol", _mock_by_symbol)

    # Clear any prior aggregator incomplete bars for test symbols
    candle_aggregator._incomplete_bars.pop(ce_sym, None)
    candle_aggregator._incomplete_bars.pop(pe_sym, None)

    try:
        with factory() as session:
            user = UserRecord(
                id=user_id,
                client_id="DUAL01",
                email="dual@example.com",
                full_name="Dual Algo User",
                password_hash="hashed",
            )
            session.add(user)
            session.commit()
            session.info["user_id"] = user_id

            bindings = bind_user_dual_contracts(
                user_id=user_id,
                db=session,
                ce_strike=25900,
                pe_strike=25600,
                expiry="2026-12-15",
                ce_lots=1,
                pe_lots=1,
                activate=True,
            )
            assert bindings["CE"]["symbol"] == ce_sym
            assert bindings["PE"]["symbol"] == pe_sym

        # Align timestamps cleanly to NSE 5-minute buckets (09:15 IST = 03:45 UTC)
        t_c1 = datetime(2026, 12, 7, 3, 46, 0, tzinfo=timezone.utc)
        t_c2 = datetime(2026, 12, 7, 3, 51, 0, tzinfo=timezone.utc)
        t_c3 = datetime(2026, 12, 7, 3, 55, 1, tzinfo=timezone.utc)

        # Feed C1 (Red), C2 (Breaks C1 low, closes Green without exceeding C1 high), C3 (Breakout > C2_HIGH)
        # simultaneously via live tick dispatcher for BOTH CE & PE
        for tok, c1_vals, c2_vals, breakout_px in (
            (ce_tok, ("150.00", "152.00", "145.00", "146.00"), ("144.00", "150.00", "143.00", "149.00"), "150.50"),
            (pe_tok, ("120.00", "122.00", "115.00", "116.00"), ("114.00", "119.00", "113.00", "118.00"), "119.50"),
        ):
            # C1 open -> high -> low -> close
            for sec, px in enumerate(c1_vals):
                _strategy_tick_dispatcher(LiveTick(
                    token=tok,
                    exchange_type=2,
                    last_traded_price=Decimal(px),
                    exchange_timestamp=t_c1 + timedelta(seconds=sec * 10),
                ))
            # C2 open -> low -> high -> close (first tick at t_c2 closes C1!)
            for sec, px in enumerate(c2_vals):
                _strategy_tick_dispatcher(LiveTick(
                    token=tok,
                    exchange_type=2,
                    last_traded_price=Decimal(px),
                    exchange_timestamp=t_c2 + timedelta(seconds=sec * 10),
                ))
            # C3 breakout tick (closes C2 & immediately triggers BUY!)
            _strategy_tick_dispatcher(LiveTick(
                token=tok,
                exchange_type=2,
                last_traded_price=Decimal(breakout_px),
                best_bid=Decimal(breakout_px) - Decimal("0.10"),
                best_ask=Decimal(breakout_px),
                exchange_timestamp=t_c3,
            ))

        dual = get_user_dual_strategy_engines(user_id)
        assert dual["CE"].setup.state == ThreeCandleState.POSITION_OPEN
        assert dual["PE"].setup.state == ThreeCandleState.POSITION_OPEN
        assert dual["CE"].setup.stop_loss_level == Decimal("142.50")
        assert dual["PE"].setup.stop_loss_level == Decimal("112.50")

        with factory() as session:
            session.info["user_id"] = user_id
            open_positions = list(session.scalars(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN")))
            assert {p.instrument_identifier for p in open_positions} == {ce_sym, pe_sym}
            assert {p.slot_id for p in open_positions} == {1, 2}

        # Immediate Stop Loss hit ONLY on PE (112.00 < 112.50 = C2_LOW 113.00 - 0.50)
        _strategy_tick_dispatcher(LiveTick(
            token=pe_tok,
            exchange_type=2,
            last_traded_price=Decimal("112.00"),
            best_bid=Decimal("111.90"),
            best_ask=Decimal("112.10"),
            exchange_timestamp=t_c3 + timedelta(seconds=5),
        ))

        assert dual["PE"].setup.state == ThreeCandleState.POSITION_CLOSED
        assert dual["CE"].setup.state == ThreeCandleState.POSITION_OPEN  # CE unaffected!

        with factory() as session:
            session.info["user_id"] = user_id
            still_open = list(session.scalars(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN")))
            assert [p.instrument_identifier for p in still_open] == [ce_sym]
            pe_sell = session.scalar(
                select(PaperOrderRecord).where(
                    PaperOrderRecord.instrument_identifier == pe_sym,
                    PaperOrderRecord.side == "SELL",
                )
            )
            assert pe_sell is not None
            assert pe_sell.status == "FILLED"
            assert pe_sell.exit_reason == "STOP_LOSS"
    finally:
        clear_user_strategy_engine(user_id)
        candle_aggregator._incomplete_bars.pop(ce_sym, None)
        candle_aggregator._incomplete_bars.pop(pe_sym, None)
        candle_aggregator._last_ltp.pop(ce_sym, None)
        candle_aggregator._last_ltp.pop(pe_sym, None)
        test_engine.dispose()


def test_14_selected_strike_rate_drives_buy_sell_sl_and_target(monkeypatch):
    """TEST 14: Selected strike's live rate drives BUY, SELL, SL (C2_LOW), and Target (+80% C2 Range) with zero fixed price."""
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from fastapi import Request
    import app.db as app_db
    import app.execution.paper_bridge as paper_bridge
    from app.auth import routes as auth_routes
    from app.execution.models import PaperOrderRecord, PaperPositionRecord
    from app.main import app
    from app.market_data.angel_one_feed import angel_one_feed
    from app.options.live_market_service import live_option_service
    from app.strategy.user_strategy_registry import clear_user_strategy_engine

    monkeypatch.setattr(auth_routes.settings, "auth_cookie_secure", False)
    test_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(test_engine)
    factory = sessionmaker(bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False)

    monkeypatch.setattr(app_db, "SessionLocal", factory)
    monkeypatch.setattr(paper_bridge, "SessionLocal", factory)
    monkeypatch.setattr(paper_bridge, "square_off_due", lambda *_: False)

    ce_sym = "NIFTY15DEC2625900CE"
    ce_tok = "990101"
    pe_sym = "NIFTY15DEC2625600PE"
    pe_tok = "990102"
    live_strike_rate = Decimal("214.50")

    monkeypatch.setattr(
        live_option_service,
        "find_nearest_contract",
        lambda strike, expiry, opt_type: (
            {"symbol": ce_sym, "token": ce_tok, "strike": 25900.0, "expiry_date": "2026-12-15"}
            if opt_type == "CE"
            else {"symbol": pe_sym, "token": pe_tok, "strike": 25600.0, "expiry_date": "2026-12-15"}
        ),
    )
    monkeypatch.setattr(
        live_option_service,
        "get_instrument_by_symbol",
        lambda sym: (
            {"symbol": ce_sym, "token": ce_tok, "strike": 25900.0, "expiry_date": "2026-12-15"}
            if sym == ce_sym
            else ({"symbol": pe_sym, "token": pe_tok, "strike": 25600.0, "expiry_date": "2026-12-15"} if sym == pe_sym else None)
        ),
    )
    angel_one_feed.last_ltp[ce_tok] = live_strike_rate
    angel_one_feed.last_ltp[ce_sym] = live_strike_rate

    def _override_db(request: Request = None):
        session = factory()
        if request is not None and getattr(getattr(request, "state", None), "user_id", None):
            session.info["user_id"] = request.state.user_id
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[app_db.get_db] = _override_db
    user_id = None
    try:
        client = TestClient(app, base_url="http://testserver")
        assert client.post(
            "/api/v1/auth/signup",
            json={"full_name": "Strike Rate", "client_id": "SR259", "email": "sr@example.com", "password": "Strong-Password-123!"},
        ).status_code == 201
        login = client.post("/api/v1/auth/login", json={"client_id": "SR259", "password": "Strong-Password-123!"})
        assert login.status_code == 200
        user_id = login.json()["user"]["id"]
        csrf = client.cookies.get("nifty_csrf", "")

        res = client.post(
            "/api/v1/strategy/three-candle/simulate-entry",
            json={"side": "CE", "ce_strike": 25900, "pe_strike": 25600, "expiry": "2026-12-15"},
            headers={"X-CSRF-Token": csrf},
        )
        assert res.status_code == 200
        summary = res.json()["summary"]
        assert summary["position"]["selected_ce_contract"] == ce_sym

        # Confirm levels & fill are scaled strictly to ₹214.50 strike price (not 25880 or 125.25)
        sl = Decimal(summary["levels"]["c2_low_sl"])
        tgt = Decimal(summary["levels"]["target_level"])
        fill = Decimal(summary["position"]["actual_entry_avg_fill"])
        assert Decimal("180") < sl < Decimal("220")
        assert Decimal("205") < fill < Decimal("230")
        assert tgt > fill

        with factory() as session:
            session.info["user_id"] = user_id
            pos = session.scalar(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN"))
            assert pos is not None
            assert pos.instrument_identifier == ce_sym
            assert pos.stop_loss_price == sl
            assert pos.target_price == tgt
    finally:
        if user_id:
            clear_user_strategy_engine(user_id)
        angel_one_feed.last_ltp.pop(ce_tok, None)
        angel_one_feed.last_ltp.pop(ce_sym, None)
        app.dependency_overrides.pop(app_db.get_db, None)
        test_engine.dispose()


def test_15_insufficient_capital_records_rejected_order_and_notifies(monkeypatch):
    """TEST 15: Insufficient available capital records a REJECTED order and surfaces explicit reason."""
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from fastapi import Request
    import app.db as app_db
    import app.execution.paper_bridge as paper_bridge
    from app.auth import routes as auth_routes
    from app.execution.models import PaperOrderRecord, PaperPositionRecord
    from app.main import app
    from app.market_data.angel_one_feed import angel_one_feed
    from app.options.live_market_service import live_option_service
    from app.portfolio.schemas import PortfolioAccountUpdate
    from app.portfolio.service import update_portfolio_account
    from app.strategy.user_strategy_registry import clear_user_strategy_engine

    monkeypatch.setattr(auth_routes.settings, "auth_cookie_secure", False)
    test_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(test_engine)
    factory = sessionmaker(bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False)

    monkeypatch.setattr(app_db, "SessionLocal", factory)
    monkeypatch.setattr(paper_bridge, "SessionLocal", factory)
    monkeypatch.setattr(paper_bridge, "square_off_due", lambda *_: False)

    ce_sym = "NIFTY15DEC2625900CE"
    ce_tok = "990201"
    pe_sym = "NIFTY15DEC2625600PE"
    pe_tok = "990202"
    angel_one_feed.last_ltp[ce_tok] = Decimal("200.00")
    angel_one_feed.last_ltp[ce_sym] = Decimal("200.00")

    monkeypatch.setattr(
        live_option_service,
        "find_nearest_contract",
        lambda strike, expiry, opt_type: (
            {"symbol": ce_sym, "token": ce_tok, "strike": 25900.0, "expiry_date": "2026-12-15"}
            if opt_type == "CE"
            else {"symbol": pe_sym, "token": pe_tok, "strike": 25600.0, "expiry_date": "2026-12-15"}
        ),
    )
    monkeypatch.setattr(
        live_option_service,
        "get_instrument_by_symbol",
        lambda sym: (
            {"symbol": ce_sym, "token": ce_tok, "strike": 25900.0, "expiry_date": "2026-12-15"}
            if sym == ce_sym
            else ({"symbol": pe_sym, "token": pe_tok, "strike": 25600.0, "expiry_date": "2026-12-15"} if sym == pe_sym else None)
        ),
    )

    def _override_db(request: Request = None):
        session = factory()
        if request is not None and getattr(getattr(request, "state", None), "user_id", None):
            session.info["user_id"] = request.state.user_id
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[app_db.get_db] = _override_db
    user_id = None
    try:
        client = TestClient(app, base_url="http://testserver")
        assert client.post(
            "/api/v1/auth/signup",
            json={"full_name": "Low Cap", "client_id": "LC101", "email": "lc@example.com", "password": "Strong-Password-123!"},
        ).status_code == 201
        login = client.post("/api/v1/auth/login", json={"client_id": "LC101", "password": "Strong-Password-123!"})
        assert login.status_code == 200
        user_id = login.json()["user"]["id"]
        csrf = client.cookies.get("nifty_csrf", "")

        # Set capital to only ₹1,000 while 1 lot @ ₹200 = ₹13,000
        with factory() as session:
            session.info["user_id"] = user_id
            update_portfolio_account(session, PortfolioAccountUpdate(total_capital=Decimal("1000.00")))

        res = client.post(
            "/api/v1/strategy/three-candle/simulate-entry",
            json={"side": "CE", "ce_strike": 25900, "pe_strike": 25600, "expiry": "2026-12-15"},
            headers={"X-CSRF-Token": csrf},
        )
        assert res.status_code == 409
        assert "Insufficient available capital" in res.json()["detail"]

        with factory() as session:
            session.info["user_id"] = user_id
            rej = session.scalar(select(PaperOrderRecord).where(PaperOrderRecord.status == "REJECTED"))
            assert rej is not None
            assert rej.rejection_reason is not None
            assert "Insufficient available capital" in rej.rejection_reason
            assert session.scalar(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN")) is None
    finally:
        if user_id:
            clear_user_strategy_engine(user_id)
        angel_one_feed.last_ltp.pop(ce_tok, None)
        angel_one_feed.last_ltp.pop(ce_sym, None)
        app.dependency_overrides.pop(app_db.get_db, None)
        test_engine.dispose()


def test_red_candle_that_invalidates_c2_becomes_new_c1():
    """A red Candle 2 invalidates the setup and starts the next one as its Candle 1.

    Replays NIFTY15DEC2626000PE on 9 Dec 2026, 12:30-12:45 IST.
    """
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY15DEC2626000PE")
    t0 = datetime(2026, 12, 9, 7, 0, tzinfo=timezone.utc)

    def bar(i, o, h, l, c):
        return CandleData(open=Decimal(o), high=Decimal(h), low=Decimal(l), close=Decimal(c),
                          timestamp=t0 + timedelta(minutes=5 * i), volume=0)

    engine.process_candle(bar(0, "194.35", "194.70", "180.40", "184.35"))  # C1 red
    engine.process_candle(bar(1, "184.70", "187.75", "170.05", "172.00"))  # red C2 -> new C1
    assert engine.setup.state == ThreeCandleState.WAITING_FOR_SECOND_CANDLE
    assert engine.setup.c1.high == Decimal("187.75")
    assert engine.setup.c1.low == Decimal("170.05")
    assert engine.history[-1].invalidation_reason == "Candle 2 closed red or doji. Must close green."

    engine.process_candle(bar(2, "172.25", "176.55", "164.70", "172.30"))  # valid green C2
    assert engine.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert engine.setup.entry_trigger_level == Decimal("176.55")
    assert engine.setup.stop_loss_level == Decimal("164.20")


def test_green_candle_that_invalidates_c2_does_not_start_setup():
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 12, 9, 6, 50, tzinfo=timezone.utc)
    engine.process_candle(CandleData(open=Decimal("198.60"), high=Decimal("200.85"), low=Decimal("186.00"),
                                     close=Decimal("191.95"), timestamp=t0, volume=0))
    engine.process_candle(CandleData(open=Decimal("193.45"), high=Decimal("198.25"), low=Decimal("187.85"),
                                     close=Decimal("194.35"), timestamp=t0 + timedelta(minutes=5), volume=0))
    assert engine.setup.state == ThreeCandleState.INVALIDATED
    assert engine.setup.invalidation_reason == "Candle 2 failed to break Candle 1 low."
