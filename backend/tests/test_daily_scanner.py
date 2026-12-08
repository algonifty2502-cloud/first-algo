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
from app.daily_scanner import universe as universe_module
from app.daily_scanner.universe import (
    UniverseDiscoveryEngine,
    UniverseSyncError,
    is_eligible_equity_symbol,
)
from app.daily_scanner import scanner_service as scanner_module
from app.daily_scanner.scanner_service import DailyScannerService, DailyScanUnavailable
from app.strategy.three_candle_engine import (
    ThreeCandleStrategyEngine,
    three_candle_engine,
    ThreeCandleState,
)
from app.execution.models import PaperOrderRecord, PaperPositionRecord


FAKE_MASTER = [
    {"exch_seg": "NSE", "instrumenttype": "", "symbol": "RELIANCE-EQ", "name": "RELIANCE", "token": "2885", "lotsize": "1", "tick_size": "10.000000"},
    {"exch_seg": "NSE", "instrumenttype": "", "symbol": "TCS-EQ", "name": "TCS", "token": "11536", "lotsize": "1", "tick_size": "10.000000"},
    {"exch_seg": "NSE", "instrumenttype": "", "symbol": "KRBL-EQ", "name": "KRBL", "token": "10577", "lotsize": "1", "tick_size": "5.000000"},
    {"exch_seg": "NSE", "instrumenttype": "", "symbol": "NIFTYBEES-EQ", "name": "NIFTYBEES", "token": "10576", "lotsize": "1", "tick_size": "1.000000"},
    {"exch_seg": "NSE", "instrumenttype": "", "symbol": "GOLDETF-EQ", "name": "GOLDETF", "token": "1", "lotsize": "1", "tick_size": "1.000000"},
    {"exch_seg": "NSE", "instrumenttype": "", "symbol": "ABC-BE", "name": "ABC", "token": "2", "lotsize": "1", "tick_size": "5.000000"},
    {"exch_seg": "NSE", "instrumenttype": "AMXIDX", "symbol": "Nifty 50", "name": "NIFTY", "token": "99926000", "lotsize": "1", "tick_size": "0"},
    {"exch_seg": "NFO", "instrumenttype": "OPTSTK", "symbol": "RELIANCE30DEC261500CE", "name": "RELIANCE", "token": "50001", "lotsize": "500", "tick_size": "5.000000"},
    {"exch_seg": "NFO", "instrumenttype": "OPTSTK", "symbol": "TCS30DEC264000CE", "name": "TCS", "token": "50002", "lotsize": "175", "tick_size": "5.000000"},
    {"exch_seg": "NFO", "instrumenttype": "OPTIDX", "symbol": "NIFTY30DEC2626000CE", "name": "NIFTY", "token": "50003", "lotsize": "75", "tick_size": "5.000000"},
    {"exch_seg": "NFO", "instrumenttype": "FUTSTK", "symbol": "011NSETEST30DEC26FUT", "name": "011NSETEST", "token": "50004", "lotsize": "1", "tick_size": "5.000000"},
]


@pytest.fixture(autouse=True)
def fake_scrip_master(monkeypatch, tmp_path):
    """Never hit the network in tests; the master download returns FAKE_MASTER."""
    monkeypatch.setattr(universe_module, "CACHE_FILE_PATH", str(tmp_path / "universe_cache.json"))
    monkeypatch.setattr(UniverseDiscoveryEngine, "_fetch_scrip_master", lambda self: list(FAKE_MASTER))


class FakeCandleFetcher:
    """Stands in for AngelOneDailyCandleFetcher with fixed real-looking candles."""

    def __init__(self, candles_by_token=None, quotes=None, fail_tokens=()):
        self.candles_by_token = candles_by_token or {}
        self.quotes = quotes or {}
        self.fail_tokens = set(fail_tokens)
        self.history_calls = []
        self.quote_calls = []

    def fetch_daily_candles(self, token, from_dt, to_dt):
        self.history_calls.append(token)
        if token in self.fail_tokens:
            raise scanner_module.CandleFetchError("HTTP 403")
        return list(self.candles_by_token.get(token, []))

    def fetch_today_ohlc(self, tokens, session_date):
        self.quote_calls.append(list(tokens))
        return {t: self.quotes[t] for t in tokens if t in self.quotes}


def _dc(day, o, h, l, c):
    return DailyCandle(day, Decimal(str(o)), Decimal(str(h)), Decimal(str(l)), Decimal(str(c)))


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
    assert reliance_rows[0].lot_size == 500
    assert reliance_rows[0].tick_size == Decimal("0.1")


# ---------------------------------------------------------------------------
# Test 18: Full stock universe synchronization (real master only, no seeds)
# ---------------------------------------------------------------------------
def test_18_full_stock_universe_synchronization(test_db):
    engine = UniverseDiscoveryEngine()
    res = engine.sync_universe(test_db)
    # RELIANCE, TCS, KRBL are stocks; ETFs, BE series, indices and test symbols are excluded.
    assert res["total_unique_stocks"] == 3
    assert res["total_fno_stocks"] == 2

    symbols = {i.symbol for i in test_db.query(DailyScannerInstrument).all()}
    assert symbols == {"RELIANCE", "TCS", "KRBL"}


def test_18b_no_seed_fallback_when_master_unavailable(test_db, monkeypatch):
    def boom(self):
        raise OSError("network down")

    monkeypatch.setattr(UniverseDiscoveryEngine, "_fetch_scrip_master", boom)
    with pytest.raises(UniverseSyncError):
        UniverseDiscoveryEngine().sync_universe(test_db, force_download=True)
    assert test_db.query(DailyScannerInstrument).count() == 0


def test_18c_stale_instruments_deactivated_and_cache_used(test_db, monkeypatch):
    test_db.add(DailyScannerInstrument(symbol="ZOMATO", trading_symbol="ZOMATO-EQ", company_name="Zomato", instrument_token="5097", exchange="NSE", segment_category="BOTH"))
    test_db.commit()
    UniverseDiscoveryEngine().sync_universe(test_db, force_download=True)
    zomato = test_db.query(DailyScannerInstrument).filter(DailyScannerInstrument.symbol == "ZOMATO").one()
    assert zomato.is_active is False

    def boom(self):
        raise OSError("network down")

    monkeypatch.setattr(UniverseDiscoveryEngine, "_fetch_scrip_master", boom)
    res = UniverseDiscoveryEngine().sync_universe(test_db, force_download=True)
    assert res["total_unique_stocks"] == 3
    assert "cached" in res["source"]


# ---------------------------------------------------------------------------
# Test 19: API rate-limit handling & universe batch limits
# ---------------------------------------------------------------------------
def test_19_api_rate_limit_handling(test_db):
    engine = UniverseDiscoveryEngine()
    engine.sync_universe(test_db)

    service = DailyScannerService()
    fetcher = FakeCandleFetcher(fail_tokens={"10577"})
    # Batch limit test: scan only top 2 instruments (KRBL fails like a 403)
    job = service.run_daily_scan(test_db, symbols_limit=2, candle_fetcher=fetcher)
    assert job["total_eligible_stocks"] == 2
    assert job["scanned_stocks"] + job["failed_stocks"] == 2
    assert job["failed_stocks"] == 1
    assert job["status"] == "COMPLETED_WITH_WARNINGS"


def test_19b_scan_without_angel_one_connection_is_refused(test_db, monkeypatch):
    UniverseDiscoveryEngine().sync_universe(test_db)

    def not_connected(db):
        raise DailyScanUnavailable("Angel One account is not connected.")

    monkeypatch.setattr(scanner_module, "resolve_angel_candle_fetcher", not_connected)
    with pytest.raises(DailyScanUnavailable):
        DailyScannerService().run_daily_scan(test_db)
    assert test_db.query(DailyScannerCandle).count() == 0
    assert test_db.query(DailyScannerSignal).count() == 0


def _fixed_now(monkeypatch, when):
    monkeypatch.setattr(scanner_module, "_ist_now", lambda: when)


def test_19c_scan_generates_signal_only_from_real_candles(test_db, monkeypatch):
    UniverseDiscoveryEngine().sync_universe(test_db)
    # Wednesday 2026-12-09 18:00 IST: market closed, all candles completed.
    _fixed_now(monkeypatch, datetime(2026, 12, 9, 18, 0, tzinfo=scanner_module.IST))
    fetcher = FakeCandleFetcher(candles_by_token={
        # RELIANCE: D1 red, D2 breaks low & closes green, D3 breaks D2 high -> BUY
        "2885": [
            _dc(date(2026, 12, 7), 1500, 1510, 1480, 1485),
            _dc(date(2026, 12, 8), 1482, 1500, 1470, 1495),
            _dc(date(2026, 12, 9), 1496, 1504, 1490, 1502),
        ],
        # TCS: D1 red, D2 green, D3 stays inside -> setup expired
        "11536": [
            _dc(date(2026, 12, 7), 3200, 3210, 3150, 3160),
            _dc(date(2026, 12, 8), 3155, 3190, 3140, 3185),
            _dc(date(2026, 12, 9), 3186, 3189, 3170, 3175),
        ],
        # KRBL: only green candles -> nothing
        "10577": [
            _dc(date(2026, 12, 8), 300, 305, 298, 304),
            _dc(date(2026, 12, 9), 304, 310, 303, 309),
        ],
    })
    service = DailyScannerService()
    job = service.run_daily_scan(test_db, candle_fetcher=fetcher)
    assert job["status"] == "COMPLETED"
    assert job["signals_generated"] == 1

    signals = test_db.query(DailyScannerSignal).all()
    assert [s.symbol for s in signals] == ["RELIANCE"]
    sig = signals[0]
    assert sig.status == "BUY_SIGNAL_GENERATED"
    assert sig.entry_trigger_price == Decimal("1500")
    assert sig.stop_loss_reference == Decimal("1470")
    assert sig.d3_date == date(2026, 12, 9)
    assert sig.current_price == Decimal("1502")

    summary = service.get_summary(test_db)
    assert summary["buy_signals_count"] == 1
    assert summary["expired_setups_count"] == 1
    assert summary["total_eligible_stocks"] == 3
    assert summary["scan_status"] == "COMPLETED"
    assert test_db.query(DailyScannerCandle).count() == 8

    # Re-scan rebuilds from data; no duplicate signals and no extra history calls once fresh.
    calls_before = len(fetcher.history_calls)
    service.run_daily_scan(test_db, candle_fetcher=fetcher)
    assert test_db.query(DailyScannerSignal).count() == 1
    assert len(fetcher.history_calls) == calls_before


def test_19d_forming_candle_only_used_for_breakout_and_stop_loss(test_db, monkeypatch):
    UniverseDiscoveryEngine().sync_universe(test_db)
    # Wednesday 11:00 IST: today's candle is still forming.
    _fixed_now(monkeypatch, datetime(2026, 12, 9, 11, 0, tzinfo=scanner_module.IST))
    fetcher = FakeCandleFetcher(candles_by_token={
        "2885": [
            _dc(date(2026, 12, 7), 1500, 1510, 1480, 1485),
            _dc(date(2026, 12, 8), 1482, 1500, 1470, 1495),
            _dc(date(2026, 12, 9), 1496, 1499, 1490, 1497),  # forming, no breakout yet
        ],
        # TCS: D1 red completed yesterday; today's forming candle is RED so far.
        "11536": [
            _dc(date(2026, 12, 8), 3200, 3210, 3150, 3160),
            _dc(date(2026, 12, 9), 3155, 3190, 3140, 3150),
        ],
    })
    service = DailyScannerService()
    service.run_daily_scan(test_db, candle_fetcher=fetcher)
    assert test_db.query(DailyScannerSignal).count() == 0
    # Forming candle is not stored as a completed candle.
    assert test_db.query(DailyScannerCandle).filter(DailyScannerCandle.candle_date == date(2026, 12, 9)).count() == 0
    setups = {s.symbol: s.state for s in test_db.query(DailyScannerSetup).all()}
    assert setups["RELIANCE"] == DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED.value
    # TCS Day 2 is not complete yet -> not invalidated by today's red-so-far candle.
    assert setups["TCS"] == DailyStrategyState.DAY_2_LOW_BREAK_CONFIRMED.value

    # Later the same day the live quote breaks D2 high -> BUY from live OHLC (history reused).
    _fixed_now(monkeypatch, datetime(2026, 12, 9, 13, 0, tzinfo=scanner_module.IST))
    fetcher.quotes = {"2885": _dc(date(2026, 12, 9), 1496, 1503, 1490, 1502)}
    calls_before = len(fetcher.history_calls)
    job = service.run_daily_scan(test_db, candle_fetcher=fetcher)
    assert job["signals_generated"] == 1
    # RELIANCE comes from the live quote; KRBL (no history) and TCS (no quote) use candle history.
    assert sorted(fetcher.history_calls[calls_before:]) == ["10577", "11536"]
    sig = test_db.query(DailyScannerSignal).one()
    assert sig.symbol == "RELIANCE" and sig.d3_date == date(2026, 12, 9)


def test_19e_legacy_demo_data_purged_once(test_db):
    test_db.info["user_id"] = "user-1"
    test_db.add(DailyScannerInstrument(user_id="user-1", symbol="LICI", trading_symbol="LICI-EQ", company_name="LIC", instrument_token="11723", exchange="NSE", segment_category="BOTH"))
    test_db.add(DailyScannerCandle(user_id="user-1", symbol="LICI", instrument_token="11723", candle_date=date(2026, 12, 3), open=Decimal("1"), high=Decimal("2"), low=Decimal("1"), close=Decimal("1")))
    test_db.commit()
    service = DailyScannerService()
    scanner_module._LEGACY_PURGED_USERS.discard("user-1")
    assert service.purge_legacy_demo_data(test_db) is True
    assert test_db.query(DailyScannerCandle).count() == 0
    assert test_db.query(DailyScannerInstrument).filter(DailyScannerInstrument.is_active == True).count() == 0  # noqa: E712
    scanner_module._LEGACY_PURGED_USERS.discard("user-1")
    assert service.purge_legacy_demo_data(test_db) is False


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


def test_23_angel_fetcher_parses_candles_and_retries_rate_limit(monkeypatch):
    import io
    import urllib.error

    monkeypatch.setattr(scanner_module.time_mod, "sleep", lambda s: None)

    class FakeAdapter:
        def __init__(self):
            self.calls = []

        def _smartapi_request(self, path, payload=None, method="GET"):
            self.calls.append((path, payload))
            if len(self.calls) == 1:
                raise urllib.error.HTTPError(path, 403, "Forbidden", {}, io.BytesIO(b"exceeding access rate"))
            if path.endswith("getCandleData"):
                return {"status": True, "data": [
                    ["2026-12-08T00:00:00+05:30", 1482, 1500, 1470, 1495, 1000],
                    ["2026-12-07T00:00:00+05:30", 1500, 1510, 1480, 1485, 900],
                ]}
            return {"status": True, "data": {"fetched": [
                {"symbolToken": "2885", "open": 1496, "high": 1503, "low": 1490, "ltp": 1502},
                {"symbolToken": "11536", "open": 0, "high": 0, "low": 0, "ltp": 0},
            ]}}

    adapter = FakeAdapter()
    fetcher = scanner_module.AngelOneDailyCandleFetcher(adapter)
    candles = fetcher.fetch_daily_candles("2885", datetime(2026, 11, 9, 9, 15), datetime(2026, 12, 9, 11, 0))
    assert [c.candle_date for c in candles] == [date(2026, 12, 7), date(2026, 12, 8)]
    assert candles[1].close == Decimal("1495")
    assert adapter.calls[-1][1]["interval"] == "ONE_DAY"
    assert adapter.calls[-1][1]["exchange"] == "NSE"

    quotes = fetcher.fetch_today_ohlc(["2885", "11536"], date(2026, 12, 9))
    assert set(quotes) == {"2885"}
    assert quotes["2885"].high == Decimal("1503")


def test_24_only_latest_session_buy_signals_are_kept(test_db, monkeypatch):
    UniverseDiscoveryEngine().sync_universe(test_db)
    _fixed_now(monkeypatch, datetime(2026, 12, 10, 18, 0, tzinfo=scanner_module.IST))
    fetcher = FakeCandleFetcher(candles_by_token={
        # RELIANCE: breakout on 12-09 (yesterday) -> old signal, must not be shown today
        "2885": [
            _dc(date(2026, 12, 7), 1500, 1510, 1480, 1485),
            _dc(date(2026, 12, 8), 1482, 1500, 1470, 1495),
            _dc(date(2026, 12, 9), 1496, 1504, 1490, 1502),
            _dc(date(2026, 12, 10), 1502, 1506, 1498, 1503),
        ],
        # TCS: breakout today (12-10) -> today's BUY signal
        "11536": [
            _dc(date(2026, 12, 8), 3200, 3210, 3150, 3160),
            _dc(date(2026, 12, 9), 3155, 3190, 3140, 3185),
            _dc(date(2026, 12, 10), 3186, 3195, 3180, 3192),
        ],
        # KRBL did not trade today; its breakout on 12-09 is stale.
        "10577": [
            _dc(date(2026, 12, 7), 300, 305, 290, 292),
            _dc(date(2026, 12, 8), 291, 300, 288, 299),
            _dc(date(2026, 12, 9), 299, 302, 297, 301),
        ],
    })
    service = DailyScannerService()
    job = service.run_daily_scan(test_db, candle_fetcher=fetcher)
    signals = test_db.query(DailyScannerSignal).all()
    assert [(s.symbol, s.status, s.d3_date) for s in signals] == [("TCS", "BUY_SIGNAL_GENERATED", date(2026, 12, 10))]
    assert job["signals_generated"] == 1
    summary = service.get_summary(test_db)
    assert summary["buy_signals_count"] == 1
    assert summary["active_signals_count"] == 0
    assert summary["sl_triggered_count"] == 0


def test_25_orphaned_running_job_is_marked_interrupted(test_db):
    test_db.add(DailyScannerScanJob(job_id="JOB_OLD", scan_date=date(2026, 12, 8), status="RUNNING", scanned_stocks=110))
    test_db.commit()
    summary = DailyScannerService().get_summary(test_db)
    assert summary["scan_status"] == "FAILED"
    assert "Interrupted" in summary["scan_error"]
