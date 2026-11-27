from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.db import Base
from app.market_data.schemas import Candle
from app.strategy.config import ExecutionMappingConfig, SwingConfig
from app.strategy.engine import (
    SwingKind,
    SwingLabel,
    detect_ll_lh_structures,
    detect_swings,
)
from app.strategy.models import DetectedPatternRecord, TradingSignalRecord
from app.strategy.service import persist_structure_events, read_structure_events


def ll_lh_candles() -> list[Candle]:
    highs = [100, 110, 105, 103, 100, 106, 104, 100]
    lows = [98, 100, 95, 97, 90, 93, 92, 94]
    start = datetime(2025, 1, 3, 3, 45, tzinfo=timezone.utc)
    return [
        Candle(
            timestamp=start + timedelta(minutes=index),
            open=Decimal("100"),
            high=Decimal(str(high)),
            low=Decimal(str(low)),
            close=Decimal("100"),
            volume=100,
        )
        for index, (high, low) in enumerate(zip(highs, lows))
    ]


def test_swing_points_wait_for_right_bars_to_close() -> None:
    candles = ll_lh_candles()
    config = SwingConfig(left_bars=1, right_bars=1)

    before_right_bar = detect_swings(candles[:6], config, 1)
    after_right_bar = detect_swings(candles, config, 1)

    assert not any(point.candle_index == 5 and point.kind == SwingKind.HIGH for point in before_right_bar)
    lower_high = next(
        point for point in after_right_bar
        if point.candle_index == 5 and point.kind == SwingKind.HIGH
    )
    assert lower_high.label == SwingLabel.LOWER_HIGH
    assert lower_high.confirmed_at == candles[6].timestamp + timedelta(minutes=1)


def test_ll_lh_structure_is_detected_without_execution_mapping() -> None:
    candles = ll_lh_candles()
    config = SwingConfig(left_bars=1, right_bars=1)
    swings = detect_swings(candles, config, 1)

    events = detect_ll_lh_structures("NIFTY-CE-TEST", 1, swings, config)

    assert len(events) == 1
    event = events[0]
    assert event.lower_low_at == candles[4].timestamp
    assert event.lower_high_at == candles[5].timestamp
    assert event.confirmed_at == candles[6].timestamp + timedelta(minutes=1)
    assert event.executable is False
    assert event.execution_side is None
    assert event.event_id == detect_ll_lh_structures("NIFTY-CE-TEST", 1, swings, config)[0].event_id


def test_tied_extreme_is_not_a_confirmed_swing() -> None:
    candles = ll_lh_candles()
    candles[2] = candles[2].model_copy(update={"high": candles[1].high})

    swings = detect_swings(candles, SwingConfig(left_bars=1, right_bars=1), 1)

    assert not any(point.candle_index == 1 and point.kind == SwingKind.HIGH for point in swings)


def test_execution_mapping_stays_disabled_without_explicit_confirmation() -> None:
    mapping = ExecutionMappingConfig()

    assert mapping.enabled is False
    assert mapping.execution_side is None


def test_structure_and_disabled_signal_are_persisted_once() -> None:
    config = SwingConfig(left_bars=1, right_bars=1)
    candles = ll_lh_candles()
    swings = detect_swings(candles, config, 1)
    events = detect_ll_lh_structures("NIFTY-CE-TEST", 1, swings, config)
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            inserted = persist_structure_events(session, events, config)
            duplicate = persist_structure_events(session, events, config)
            persisted_events = read_structure_events(session, "NIFTY-CE-TEST")
            signals = list(session.scalars(select(TradingSignalRecord)))
            stored_patterns = list(session.scalars(select(DetectedPatternRecord)))
    finally:
        engine.dispose()

    assert inserted == 1
    assert duplicate == 0
    assert len(persisted_events) == 1
    assert len(stored_patterns) == 1
    assert len(signals) == 1
    assert signals[0].executable is False
    assert signals[0].execution_side is None
    assert signals[0].mapping_state == "disabled_pending_confirmation"
