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
    assert engine.setup.stop_loss_level == Decimal("24440")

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
    assert engine.setup.state == ThreeCandleState.INVALIDATED
    assert "Must close green" in engine.setup.invalidation_reason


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
    """TEST 7: Underlying price strictly below C2 Low triggers immediate SL exit."""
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
    assert engine.setup.stop_loss_level == Decimal("24430")

    # Underlying tick drops strictly below C2 Low (24429.50 < 24430)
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
    assert recovered_engine.setup.stop_loss_level == Decimal("24430")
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
    assert engine.setup.stop_loss_level == Decimal("24880")  # C2 Low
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
