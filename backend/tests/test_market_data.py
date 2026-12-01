from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.db import Base
from app.market_data.models import CandleRecord
from app.market_data.schemas import Candle
from app.market_data.service import (
    CandleImportError,
    aggregate_candles,
    detect_missing_candles,
    parse_candle_csv,
    persist_candles,
    get_candles,
    record_to_candle,
    validate_candle_timeframe,
)


def candle(hour: int, minute: int, close: str = "101", volume: int = 10) -> Candle:
    timestamp = datetime(2025, 1, 3, hour, minute, tzinfo=timezone.utc)
    return Candle(
        timestamp=timestamp,
        open=Decimal("100"),
        high=Decimal("103"),
        low=Decimal("99"),
        close=Decimal(close),
        volume=volume,
    )


def test_aggregates_five_minute_ohlcv_from_ordered_minutes() -> None:
    source = [candle(3, 47, "101", 3), candle(3, 45, "100.5", 1), candle(3, 49, "102", 5)]

    result = aggregate_candles(source, 5)

    assert len(result) == 1
    assert result[0].timestamp == datetime(2025, 1, 3, 3, 45, tzinfo=timezone.utc)
    assert result[0].open == Decimal("100")
    assert result[0].high == Decimal("103")
    assert result[0].low == Decimal("99")
    assert result[0].close == Decimal("102")
    assert result[0].volume == 9


def test_aggregates_fifteen_minute_candle() -> None:
    source = [candle(3, minute) for minute in range(45, 60)]

    result = aggregate_candles(source, 15)

    assert len(result) == 1
    assert result[0].timestamp == datetime(2025, 1, 3, 3, 45, tzinfo=timezone.utc)
    assert result[0].volume == 150


def test_detects_only_missing_intraday_candle_starts() -> None:
    missing, truncated = detect_missing_candles([candle(3, 45), candle(3, 48)], 1)

    assert missing == [
        datetime(2025, 1, 3, 3, 46, tzinfo=timezone.utc),
        datetime(2025, 1, 3, 3, 47, tzinfo=timezone.utc),
    ]
    assert not truncated


def test_ignores_overnight_gap() -> None:
    candles = [candle(9, 59), Candle(
        timestamp=datetime(2025, 1, 6, 3, 45, tzinfo=timezone.utc),
        open=Decimal("100"), high=Decimal("103"), low=Decimal("99"), close=Decimal("101"), volume=10,
    )]

    missing, truncated = detect_missing_candles(candles, 1)

    assert missing == []
    assert not truncated


def test_csv_import_requires_timezone_and_valid_ohlc() -> None:
    valid = "timestamp,open,high,low,close,volume\n2025-01-03T09:15:00+05:30,100,103,99,101,10\n"
    assert len(parse_candle_csv(valid)) == 1

    with pytest.raises(CandleImportError, match="row 2"):
        parse_candle_csv("timestamp,open,high,low,close,volume\n2025-01-03T09:15:00,100,103,99,101,10\n")

    with pytest.raises(CandleImportError, match="row 2"):
        parse_candle_csv("timestamp,open,high,low,close,volume\n2025-01-03T09:15:00Z,100,98,99,101,10\n")


def test_csv_import_rejects_duplicate_timestamps() -> None:
    data = (
        "timestamp,open,high,low,close,volume\n"
        "2025-01-03T09:15:00Z,100,103,99,101,10\n"
        "2025-01-03T09:15:00+00:00,100,103,99,101,10\n"
    )

    with pytest.raises(CandleImportError, match="Duplicate timestamp"):
        parse_candle_csv(data)


def test_five_minute_import_alignment_uses_0915_ist_session_open() -> None:
    valid = [candle(3, 45), candle(3, 50)]
    validate_candle_timeframe(valid, 5)

    with pytest.raises(CandleImportError, match="not aligned to a 5-minute"):
        validate_candle_timeframe([candle(3, 46)], 5)


def test_direct_five_minute_candles_are_returned_before_minute_aggregation() -> None:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    bars = [candle(3, 45, "101", 50), candle(3, 50, "102", 75)]
    try:
        with Session(engine) as session:
            persist_candles(session, "NIFTY-ATM-CE-5M", bars, 5, "historical")
            records = get_candles(session, "NIFTY-ATM-CE-5M", timeframe_minutes=5)
    finally:
        engine.dispose()

    assert [record.timeframe_minutes for record in records] == [5, 5]
    assert [record_to_candle(record).timestamp for record in records] == [bar.timestamp for bar in bars]


def test_database_duplicate_prevention_is_idempotent() -> None:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            first = persist_candles(session, "TEST-CE", [candle(3, 45)], 1, "historical")
            duplicate = persist_candles(session, "TEST-CE", [candle(3, 45)], 1, "historical")
            total = len(list(session.scalars(select(CandleRecord))))
    finally:
        engine.dispose()

    assert first == 1
    assert duplicate == 0
    assert total == 1


def test_candle_aggregator_maintains_separate_state_for_underlying_and_option() -> None:
    from app.market_data.candle_aggregator import LiveCandleAggregator
    from app.market_data.angel_one_feed import LiveTick

    aggregator = LiveCandleAggregator()
    now = datetime(2026, 11, 30, 9, 16, 0, tzinfo=timezone.utc)

    # Ingest tick for NIFTY 50
    tick_nifty = LiveTick(
        token="26000",
        exchange_type=1,
        last_traded_price=Decimal("24812.50"),
        exchange_timestamp=now,
        volume=100,
    )
    res_nifty = aggregator.process_tick(tick_nifty, instrument_override="NIFTY 50")
    assert res_nifty["type"] == "candle_update"
    assert res_nifty["ltp"] == "24812.50"

    # Ingest tick for CE Option
    tick_opt = LiveTick(
        token="99999",
        exchange_type=2,
        last_traded_price=Decimal("152.40"),
        exchange_timestamp=now,
        volume=25,
    )
    res_opt = aggregator.process_tick(tick_opt, instrument_override="SIM:NIFTY:20261203:25850:CE")
    assert res_opt["type"] == "candle_update"
    assert res_opt["ltp"] == "152.40"

    # Verify state isolation
    nifty_state = aggregator.get_live_state("NIFTY 50")
    opt_state = aggregator.get_live_state("SIM:NIFTY:20261203:25850:CE")

    assert nifty_state["ltp"] == "24812.50"
    assert opt_state["ltp"] == "152.40"
    assert nifty_state["instrument_id"] == "NIFTY 50"
    assert opt_state["instrument_id"] == "SIM:NIFTY:20261203:25850:CE"
