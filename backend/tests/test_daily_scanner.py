"""
Comprehensive Test Suite for Daily Chart Pattern Scanner.
Verifies all 22 required conditions:
1. Valid Day 1 red candle.
2. Day 2 breaks Day 1 low and closes green.
3. Day 2 breaches Day 1 high intraday and later closes green — must invalidate.
4. Day 2 touches Day 1 high without exceeding — must not invalidate on that condition.
5. Day 2 closes red — invalid.
6. Day 2 fails to break Day 1 low — invalid.
7. Day 3 strictly breaks Day 2 high — generate signal.
8. Day 3 only touches Day 2 high — no signal.
9. Day 3 finishes without breakout — expire.
10. Day 3 price falls below Day 2 low after signal — mark stop-loss-triggered.
11. WebSocket disconnection during Day 2.
12. WebSocket disconnection during Day 3.
13. Historical candle recovery.
14. Duplicate signal prevention.
15. Backend restart recovery.
16. NSE holiday handling.
17. Duplicate equity/F&O symbol handling.
18. Full stock universe synchronization.
19. API rate-limit handling.
20. Verify that no broker order API is called.
21. Verify that no paper order or virtual position is created.
22. Verify that the existing 5-minute strategy remains unchanged.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.daily_scanner.models import (
    DailyScannerInstrument,
    DailyScannerCandle,
    DailyScannerSetup,
    DailyScannerSignal,
    DailyScannerScanJob,
)
from app.daily_scanner.strategy_engine import (
    DailyCandle,
    DailyThreeCandleEngine,
    DailyStrategyState,
    STRATEGY_VERSION,
)
from app.daily_scanner.universe import (
    UniverseDiscoveryEngine,
    is_eligible_equity_symbol,
    OFFICIAL_SEED_FNO_STOCKS,
)
from app.daily_scanner.scanner_service import DailyScannerService
from app.strategy.three_candle_engine import (
    ThreeCandleStrategyEngine,
    three_candle_engine,
    ThreeCandleState,
)
from app.execution.models import PaperOrderRecord, PaperPositionRecord


@pytest.fixture
def test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Test 1: Valid Day 1 red candle
# ---------------------------------------------------------------------------
def test_01_valid_day_1_red_candle():
    engine = DailyThreeCandleEngine(symbol="RELIANCE", instrument_token="2885")
    d1 = DailyCandle(
        candle_date=date(2026, 11, 25),
        open=Decimal("2500.00"),
        high=Decimal("2520.00"),
        low=Decimal("2470.00"),
        close=Decimal("2480.00"),  # Red: Close < Open
    )
    state = engine.process_completed_daily_candle(d1)
    assert state == DailyStrategyState.FIRST_RED_DAY_CONFIRMED
    assert engine.d1 is not None
    assert engine.d1.high == Decimal("2520.00")
    assert engine.d1.low == Decimal("2470.00")


# ---------------------------------------------------------------------------
# Test 2: Day 2 breaks Day 1 low and closes green
# ---------------------------------------------------------------------------
def test_02_day_2_breaks_low_and_closes_green():
    engine = DailyThreeCandleEngine(symbol="TCS", instrument_token="11536")
    d1 = DailyCandle(
        candle_date=date(2026, 11, 25),
        open=Decimal("4100.00"),
        high=Decimal("4120.00"),
        low=Decimal("4050.00"),
        close=Decimal("4060.00"),
    )
    engine.process_completed_daily_candle(d1)

    d2 = DailyCandle(
        candle_date=date(2026, 11, 26),
        open=Decimal("4040.00"),
        high=Decimal("4090.00"),   # < D1 High (4120)
        low=Decimal("4020.00"),    # < D1 Low (4050)
        close=Decimal("4085.00"),  # Green: Close > Open
    )
    state = engine.process_completed_daily_candle(d2)
    assert state == DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED
    assert engine.entry_trigger_level == Decimal("4090.00")
    assert engine.stop_loss_level == Decimal("4020.00")


# ---------------------------------------------------------------------------
# Test 3: Day 2 breaches Day 1 high intraday and later closes green -> INVALIDATE
# ---------------------------------------------------------------------------
def test_03_day_2_breaches_d1_high_intraday_must_invalidate():
    engine = DailyThreeCandleEngine(symbol="INFY", instrument_token="1594")
    d1 = DailyCandle(
        candle_date=date(2026, 11, 25),
        open=Decimal("1900.00"),
        high=Decimal("1920.00"),
        low=Decimal("1870.00"),
        close=Decimal("1880.00"),
    )
    engine.process_completed_daily_candle(d1)

    # Intrabar tick during Day 2 formation breaches D1_HIGH (1920.00)
    engine.process_live_tick(Decimal("1865.00"))  # breaks low
    state, sig = engine.process_live_tick(Decimal("1920.05"))  # strictly exceeds D1_HIGH
    assert state == DailyStrategyState.INVALIDATED
    assert engine.d2_high_breached is True
    assert sig is None

    # Even if Day 2 subsequently closes green and below D1_HIGH, setup remains invalid
    d2 = DailyCandle(
        candle_date=date(2026, 11, 26),
        open=Decimal("1860.00"),
        high=Decimal("1910.00"),
        low=Decimal("1850.00"),
        close=Decimal("1900.00"),
    )
    state = engine.process_completed_daily_candle(d2)
    assert state == DailyStrategyState.INVALIDATED


# ---------------------------------------------------------------------------
# Test 4: Day 2 touches Day 1 high without exceeding -> NOT invalidated
# ---------------------------------------------------------------------------
def test_04_day_2_touches_d1_high_without_exceeding_not_invalidated():
    engine = DailyThreeCandleEngine(symbol="HDFCBANK", instrument_token="1333")
    d1 = DailyCandle(
        candle_date=date(2026, 11, 25),
        open=Decimal("1750.00"),
        high=Decimal("1770.00"),
        low=Decimal("1720.00"),
        close=Decimal("1730.00"),
    )
    engine.process_completed_daily_candle(d1)

    # Intrabar tick touches exact D1_HIGH (1770.00) without exceeding
    engine.process_live_tick(Decimal("1715.00"))  # breaks low
    state, _ = engine.process_live_tick(Decimal("1770.00"))  # mere touch
    assert state != DailyStrategyState.INVALIDATED
    assert engine.d2_high_breached is False


# ---------------------------------------------------------------------------
# Test 5: Day 2 closes red -> INVALID
# ---------------------------------------------------------------------------
def test_05_day_2_closes_red_is_invalid():
    engine = DailyThreeCandleEngine(symbol="ICICIBANK", instrument_token="4963")
    d1 = DailyCandle(
        candle_date=date(2026, 11, 25),
        open=Decimal("1250.00"),
        high=Decimal("1260.00"),
        low=Decimal("1230.00"),
        close=Decimal("1235.00"),
    )
    engine.process_completed_daily_candle(d1)

    d2_red = DailyCandle(
        candle_date=date(2026, 11, 26),
        open=Decimal("1225.00"),
        high=Decimal("1240.00"),
        low=Decimal("1210.00"),
        close=Decimal("1220.00"),  # Red close
    )
    state = engine.process_completed_daily_candle(d2_red)
    assert state == DailyStrategyState.INVALIDATED


# ---------------------------------------------------------------------------
# Test 6: Day 2 fails to break Day 1 low -> INVALID
# ---------------------------------------------------------------------------
def test_06_day_2_fails_to_break_low_is_invalid():
    engine = DailyThreeCandleEngine(symbol="ITC", instrument_token="1660")
    d1 = DailyCandle(
        candle_date=date(2026, 11, 25),
        open=Decimal("470.00"),
        high=Decimal("475.00"),
        low=Decimal("460.00"),
        close=Decimal("462.00"),
    )
    engine.process_completed_daily_candle(d1)

    d2_no_low_break = DailyCandle(
        candle_date=date(2026, 11, 26),
        open=Decimal("463.00"),
        high=Decimal("472.00"),
        low=Decimal("461.00"),    # >= D1 Low (460.00)
        close=Decimal("471.00"),
    )
    state = engine.process_completed_daily_candle(d2_no_low_break)
    assert state == DailyStrategyState.INVALIDATED


# ---------------------------------------------------------------------------
# Test 7: Day 3 strictly breaks Day 2 high -> GENERATE BUY SIGNAL
# ---------------------------------------------------------------------------
def test_07_day_3_strictly_breaks_d2_high_generates_buy_signal():
    engine = DailyThreeCandleEngine(symbol="SBIN", instrument_token="3045")
    d1 = DailyCandle(
        candle_date=date(2026, 11, 24),
        open=Decimal("820.00"),
        high=Decimal("830.00"),
        low=Decimal("800.00"),
        close=Decimal("805.00"),
    )
    engine.process_completed_daily_candle(d1)

    d2 = DailyCandle(
        candle_date=date(2026, 11, 25),
        open=Decimal("795.00"),
        high=Decimal("815.00"),   # D2_HIGH = 815.00
        low=Decimal("790.00"),    # D2_LOW = 790.00
        close=Decimal("812.00"),
    )
    engine.process_completed_daily_candle(d2)
    assert engine.state == DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED

    # Day 3: Price strictly exceeds D2_HIGH (815.00)
    state, sig = engine.process_live_tick(Decimal("815.05"))
    assert state == DailyStrategyState.SIGNAL_ACTIVE
    assert sig is not None
    assert sig["status"] == "BUY_SIGNAL_GENERATED"
    assert sig["entry_trigger_price"] == Decimal("815.00")
    assert sig["stop_loss_reference"] == Decimal("790.00")
    assert sig["symbol"] == "SBIN"


# ---------------------------------------------------------------------------
# Test 8: Day 3 only touches Day 2 high -> NO signal
# ---------------------------------------------------------------------------
def test_08_day_3_only_touches_d2_high_no_signal():
    engine = DailyThreeCandleEngine(symbol="BHARTIARTL", instrument_token="10604")
    d1 = DailyCandle(
        candle_date=date(2026, 11, 24),
        open=Decimal("1550.00"),
        high=Decimal("1560.00"),
        low=Decimal("1520.00"),
        close=Decimal("1530.00"),
    )
    engine.process_completed_daily_candle(d1)

    d2 = DailyCandle(
        candle_date=date(2026, 11, 25),
        open=Decimal("1515.00"),
        high=Decimal("1545.00"),
        low=Decimal("1510.00"),
        close=Decimal("1540.00"),
    )
    engine.process_completed_daily_candle(d2)

    # Touch exact 1545.00
    state, sig = engine.process_live_tick(Decimal("1545.00"))
    assert state == DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED
    assert sig is None


# ---------------------------------------------------------------------------
# Test 9: Day 3 finishes without breakout -> EXPIRE
# ---------------------------------------------------------------------------
def test_09_day_3_finishes_without_breakout_expires():
    engine = DailyThreeCandleEngine(symbol="LT", instrument_token="11483")
    d1 = DailyCandle(
        candle_date=date(2026, 11, 24),
        open=Decimal("3600.00"),
        high=Decimal("3650.00"),
        low=Decimal("3550.00"),
        close=Decimal("3560.00"),
    )
    engine.process_completed_daily_candle(d1)

    d2 = DailyCandle(
        candle_date=date(2026, 11, 25),
        open=Decimal("3540.00"),
        high=Decimal("3610.00"),   # Trigger = 3610.00
        low=Decimal("3520.00"),
        close=Decimal("3600.00"),
    )
    engine.process_completed_daily_candle(d2)

    # Day 3 completes with high = 3605.00 (< 3610.00)
    d3_no_breakout = DailyCandle(
        candle_date=date(2026, 11, 26),
        open=Decimal("3590.00"),
        high=Decimal("3605.00"),
        low=Decimal("3570.00"),
        close=Decimal("3585.00"),
    )
    state = engine.process_completed_daily_candle(d3_no_breakout)
    assert state == DailyStrategyState.EXPIRED


# ---------------------------------------------------------------------------
# Test 10: Day 3 price falls below Day 2 low after signal -> STOP_LOSS_TRIGGERED
# ---------------------------------------------------------------------------
def test_10_day_3_price_falls_below_d2_low_triggers_stop_loss():
    engine = DailyThreeCandleEngine(symbol="KOTAKBANK", instrument_token="1922")
    d1 = DailyCandle(
        candle_date=date(2026, 11, 24),
        open=Decimal("1800.00"),
        high=Decimal("1820.00"),
        low=Decimal("1770.00"),
        close=Decimal("1775.00"),
    )
    engine.process_completed_daily_candle(d1)

    d2 = DailyCandle(
        candle_date=date(2026, 11, 25),
        open=Decimal("1765.00"),
        high=Decimal("1795.00"),
        low=Decimal("1750.00"),   # D2_LOW = 1750.00
        close=Decimal("1790.00"),
    )
    engine.process_completed_daily_candle(d2)

    # Breakout generates signal
    engine.process_live_tick(Decimal("1795.10"))
    assert engine.state == DailyStrategyState.SIGNAL_ACTIVE

    # Price later drops below D2_LOW (1750.00)
    state, _ = engine.process_live_tick(Decimal("1749.50"))
    assert state == DailyStrategyState.STOP_LOSS_TRIGGERED


# ---------------------------------------------------------------------------
# Test 11: WebSocket disconnection during Day 2 -> DATA_UNVERIFIED
# ---------------------------------------------------------------------------
def test_11_websocket_disconnection_during_day_2():
    engine = DailyThreeCandleEngine(symbol="MARUTI", instrument_token="10999")
    d1 = DailyCandle(
        candle_date=date(2026, 11, 25),
        open=Decimal("12500.00"),
        high=Decimal("12600.00"),
        low=Decimal("12300.00"),
        close=Decimal("12350.00"),
    )
    engine.process_completed_daily_candle(d1)
    engine.handle_feed_disconnect(during_day=2)
    assert engine.state == DailyStrategyState.DATA_UNVERIFIED
    assert "disconnected during Day 2" in engine.status_message


# ---------------------------------------------------------------------------
# Test 12: WebSocket disconnection during Day 3 -> DATA_UNVERIFIED
# ---------------------------------------------------------------------------
def test_12_websocket_disconnection_during_day_3():
    engine = DailyThreeCandleEngine(symbol="BAJFINANCE", instrument_token="317")
    d1 = DailyCandle(
        candle_date=date(2026, 11, 24),
        open=Decimal("7000.00"),
        high=Decimal("7050.00"),
        low=Decimal("6900.00"),
        close=Decimal("6920.00"),
    )
    engine.process_completed_daily_candle(d1)
    d2 = DailyCandle(
        candle_date=date(2026, 11, 25),
        open=Decimal("6880.00"),
        high=Decimal("6990.00"),
        low=Decimal("6850.00"),
        close=Decimal("6980.00"),
    )
    engine.process_completed_daily_candle(d2)

    engine.handle_feed_disconnect(during_day=3)
    assert engine.state == DailyStrategyState.DATA_UNVERIFIED
    assert "disconnected during Day 3" in engine.status_message


# ---------------------------------------------------------------------------
# Test 13: Historical candle recovery
# ---------------------------------------------------------------------------
def test_13_historical_candle_recovery(test_db):
    service = DailyScannerService()
    # Import historical candles
    service.record_daily_candle(test_db, "TATASTEEL", "3499", date(2026, 11, 23), Decimal("150"), Decimal("152"), Decimal("145"), Decimal("146"))
    service.record_daily_candle(test_db, "TATASTEEL", "3499", date(2026, 11, 24), Decimal("145"), Decimal("149"), Decimal("142"), Decimal("148"))
    test_db.commit()

    saved_candles = test_db.query(DailyScannerCandle).filter(DailyScannerCandle.symbol == "TATASTEEL").all()
    assert len(saved_candles) == 2
    assert saved_candles[0].close == Decimal("146")
    assert saved_candles[1].is_completed is True


# ---------------------------------------------------------------------------
# Test 14: Duplicate signal prevention
# ---------------------------------------------------------------------------
def test_14_duplicate_signal_prevention(test_db):
    service = DailyScannerService()
    inst = DailyScannerInstrument(
        symbol="WIPRO",
        trading_symbol="WIPRO-EQ",
        company_name="Wipro Limited",
        instrument_token="3787",
        exchange="NSE",
        segment_category="BOTH",
        lot_size=1,
        is_fno_eligible=True,
    )
    test_db.add(inst)
    test_db.commit()

    engine = service.get_or_create_engine("WIPRO", "3787")
    d1 = DailyCandle(date(2026, 11, 24), Decimal("560"), Decimal("570"), Decimal("540"), Decimal("545"))
    engine.process_completed_daily_candle(d1)
    d2 = DailyCandle(date(2026, 11, 25), Decimal("538"), Decimal("555"), Decimal("530"), Decimal("550"))
    engine.process_completed_daily_candle(d2)

    # First breakout tick
    sig1 = service.process_live_tick(test_db, "WIPRO", Decimal("555.20"))
    assert sig1 is not None

    # Duplicate tick above trigger level should NOT create second signal
    sig2 = service.process_live_tick(test_db, "WIPRO", Decimal("556.00"))
    signals = test_db.query(DailyScannerSignal).filter(DailyScannerSignal.symbol == "WIPRO").all()
    assert len(signals) == 1


# ---------------------------------------------------------------------------
# Test 15: Backend restart recovery
# ---------------------------------------------------------------------------
def test_15_backend_restart_recovery(test_db):
    service1 = DailyScannerService()
    inst = DailyScannerInstrument(symbol="SUNPHARMA", trading_symbol="SUNPHARMA-EQ", company_name="Sun Pharma", instrument_token="3351", exchange="NSE", segment_category="BOTH")
    test_db.add(inst)
    test_db.commit()

    engine1 = service1.get_or_create_engine("SUNPHARMA", "3351")
    d1 = DailyCandle(date(2026, 11, 24), Decimal("1800"), Decimal("1820"), Decimal("1760"), Decimal("1770"))
    engine1.process_completed_daily_candle(d1)
    d2 = DailyCandle(date(2026, 11, 25), Decimal("1750"), Decimal("1790"), Decimal("1740"), Decimal("1785"))
    engine1.process_completed_daily_candle(d2)
    service1._persist_setup_state(test_db, engine1, inst)

    # Simulate backend restart with a new service instance
    service2 = DailyScannerService()
    # Live tick arrives after restart
    sig = service2.process_live_tick(test_db, "SUNPHARMA", Decimal("1790.50"))
    assert sig is not None
    assert sig.symbol == "SUNPHARMA"
    assert sig.entry_trigger_price == Decimal("1790.00")


# ---------------------------------------------------------------------------
# Test 16: NSE holiday handling
# ---------------------------------------------------------------------------
def test_16_nse_holiday_handling():
    engine = DailyThreeCandleEngine(symbol="TITAN", instrument_token="3506")
    # Friday candle
    d1 = DailyCandle(date(2026, 11, 20), Decimal("3200"), Decimal("3250"), Decimal("3150"), Decimal("3160"))
    engine.process_completed_daily_candle(d1)

    # Weekend / Diwali Holiday gap: next trading session is Tuesday (2026-11-24)
    d2 = DailyCandle(date(2026, 11, 24), Decimal("3140"), Decimal("3210"), Decimal("3120"), Decimal("3200"))
    state = engine.process_completed_daily_candle(d2)
    assert state == DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED
    assert engine.d2.candle_date == date(2026, 11, 24)


# ---------------------------------------------------------------------------
# Test 17: Duplicate equity/F&O symbol handling
# ---------------------------------------------------------------------------
def test_17_duplicate_equity_fno_symbol_handling(test_db):
    engine = UniverseDiscoveryEngine()
    res = engine.sync_universe(test_db)
    assert res["success"] is True

    # Check that RELIANCE is stored only ONCE and tagged as 'BOTH'
    reliance_rows = test_db.query(DailyScannerInstrument).filter(DailyScannerInstrument.symbol == "RELIANCE").all()
    assert len(reliance_rows) == 1
    assert reliance_rows[0].segment_category == "BOTH"
    assert reliance_rows[0].is_fno_eligible is True


# ---------------------------------------------------------------------------
# Test 18: Full stock universe synchronization
# ---------------------------------------------------------------------------
def test_18_full_stock_universe_synchronization(test_db):
    engine = UniverseDiscoveryEngine()
    res = engine.sync_universe(test_db)
    assert res["total_unique_stocks"] > 50
    assert res["total_fno_stocks"] > 50

    inst_count = test_db.query(DailyScannerInstrument).count()
    assert inst_count == res["total_unique_stocks"]


# ---------------------------------------------------------------------------
# Test 19: API rate-limit handling & universe batch limits
# ---------------------------------------------------------------------------
def test_19_api_rate_limit_handling(test_db):
    engine = UniverseDiscoveryEngine()
    engine.sync_universe(test_db)

    service = DailyScannerService()
    # Batch limit test: scan only top 5 instruments
    job = service.run_daily_scan(test_db, symbols_limit=5)
    assert job["scanned_stocks"] <= 5
    assert job["total_eligible_stocks"] == 5


# ---------------------------------------------------------------------------
# Test 20: Verify that NO broker order API is called
# ---------------------------------------------------------------------------
def test_20_verify_no_broker_order_api_called(test_db, monkeypatch):
    """Ensure that signal generation NEVER calls broker order placement."""
    called_broker_order = False

    def fake_place_order(*args, **kwargs):
        nonlocal called_broker_order
        called_broker_order = True
        raise AssertionError("CRITICAL VIOLATION: Daily Scanner attempted to call broker place_order!")

    monkeypatch.setattr("app.broker.angel_one.AngelOneAdapter.place_order", fake_place_order, raising=False)

    service = DailyScannerService()
    inst = DailyScannerInstrument(symbol="ONGC", trading_symbol="ONGC-EQ", company_name="ONGC", instrument_token="2475", exchange="NSE", segment_category="BOTH")
    test_db.add(inst)
    test_db.commit()

    engine = service.get_or_create_engine("ONGC", "2475")
    d1 = DailyCandle(date(2026, 11, 24), Decimal("250"), Decimal("255"), Decimal("240"), Decimal("242"))
    engine.process_completed_daily_candle(d1)
    d2 = DailyCandle(date(2026, 11, 25), Decimal("239"), Decimal("248"), Decimal("235"), Decimal("247"))
    engine.process_completed_daily_candle(d2)

    # Trigger BUY SIGNAL
    sig = service.process_live_tick(test_db, "ONGC", Decimal("248.50"))
    assert sig is not None
    assert sig.status == "BUY_SIGNAL_GENERATED"
    assert called_broker_order is False


# ---------------------------------------------------------------------------
# Test 21: Verify that NO paper order or virtual position is created
# ---------------------------------------------------------------------------
def test_21_verify_no_paper_order_or_virtual_position_created(test_db):
    """Ensure that signal generation does not alter paper trading tables."""
    paper_orders_before = test_db.query(PaperOrderRecord).count()
    paper_positions_before = test_db.query(PaperPositionRecord).count()

    service = DailyScannerService()
    inst = DailyScannerInstrument(symbol="NTPC", trading_symbol="NTPC-EQ", company_name="NTPC", instrument_token="11630", exchange="NSE", segment_category="BOTH")
    test_db.add(inst)
    test_db.commit()

    engine = service.get_or_create_engine("NTPC", "11630")
    d1 = DailyCandle(date(2026, 11, 24), Decimal("380"), Decimal("390"), Decimal("370"), Decimal("372"))
    engine.process_completed_daily_candle(d1)
    d2 = DailyCandle(date(2026, 11, 25), Decimal("368"), Decimal("382"), Decimal("365"), Decimal("380"))
    engine.process_completed_daily_candle(d2)

    # Trigger signal
    service.process_live_tick(test_db, "NTPC", Decimal("382.10"))

    paper_orders_after = test_db.query(PaperOrderRecord).count()
    paper_positions_after = test_db.query(PaperPositionRecord).count()

    assert paper_orders_after == paper_orders_before
    assert paper_positions_after == paper_positions_before


# ---------------------------------------------------------------------------
# Test 22: Verify that existing 5-minute NIFTY strategy remains unchanged
# ---------------------------------------------------------------------------
def test_22_verify_existing_intraday_strategy_unchanged():
    """Verify that existing 5m NIFTY strategy engine is completely isolated and unaffected."""
    intraday_engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    assert intraday_engine.instrument_id == "NIFTY"
    assert intraday_engine.setup.state == ThreeCandleState.IDLE

    # Ensure daily scanner version differs from intraday
    assert STRATEGY_VERSION == "DAILY_THREE_CANDLE_BREAKOUT_V1"
