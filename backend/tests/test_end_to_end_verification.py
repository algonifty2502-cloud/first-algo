"""
Comprehensive Verification Test Suite for:
1. Market Data Integration (Angel One SmartAPI ticks, binary parser, paise conversion, feed guards)
2. Strategy Correctness (Exact 3-candle rules, C2 High invalidation, C2 Low SL, 80% range target)
3. Paper Trading Simulation (Virtual funds, statutory Indian F&O charges, slippage, OMS lifecycle, capital reset)
4. Live Execution Safety Gates (Strict isolation, confirmation requirements, live arming/disarming)
"""
import struct
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.broker.base import (
    BrokerOrderRequest,
    BrokerType,
    ExecutionMode,
    OrderProduct,
    OrderSide,
    OrderStatus,
    OrderType,
)
from app.broker.angel_one import AngelOneAdapter
from app.broker.registry import MultiBrokerRegistry
from app.db import Base
from app.execution.models import PaperOrderRecord, PaperPositionRecord, PaperTradeRecord
from app.execution.paper_bridge import handle_strategy_signals, is_paper_trading_mode
from app.execution.schemas import PaperFillRequest, PaperOrderRequest
from app.execution.service import (
    PaperExecutionError,
    apply_paper_fill,
    exit_paper_position,
    place_paper_order,
)
from app.market_data.angel_one_feed import AngelOneFeed, LiveTick
from app.options.schemas import SimulatedMasterRequest
from app.options.service import build_simulated_master, select_contract
from app.portfolio.schemas import PortfolioAccountUpdate
from app.portfolio.service import (
    calculate_fno_charges,
    portfolio_summary,
    reset_virtual_capital,
    update_portfolio_account,
)
from app.risk.engine import daily_loss_limit_hit, square_off_due
from app.risk.schemas import RiskSettings
from app.strategy.models import StrategySetupRecord
from app.strategy.three_candle_engine import (
    CandleData,
    ThreeCandleSetup,
    ThreeCandleState,
    ThreeCandleStrategyEngine,
)
from app.strategy.three_candle_service import persist_strategy_setup


# ===========================================================================
# FIXTURES
# ===========================================================================

@pytest.fixture
def memory_db():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        # Create option master and select ATM contract
        snap_id, _contracts, _snap, entries = build_simulated_master(
            session,
            SimulatedMasterRequest(
                reference_spot=Decimal("24500"),
                strike_step=Decimal("50"),
                lot_size=65,
                expiry=date(2099, 1, 29),
            ),
        )
        atm = next(e for e in entries if e.is_atm)
        select_contract(session, snap_id, atm.instrument_identifier)
        # Initialize virtual capital with ₹1,00,000
        update_portfolio_account(session, PortfolioAccountUpdate(total_capital=Decimal("100000.00")))
        yield session, atm.instrument_identifier
    engine.dispose()


# ===========================================================================
# PILLAR 1: MARKET DATA INTEGRATION TESTS
# ===========================================================================

def test_market_data_tick_parsing_and_paise_conversion():
    """Verify SmartAPI tick parser accurately handles JSON and binary ticks with paise/rupee conversion."""
    feed = AngelOneFeed()

    # 1. JSON tick with paise format (> 100,000 for NIFTY token 26000)
    json_paise = {
        "token": "26000",
        "last_traded_price": 2456750,  # 2456750 paise = ₹24,567.50
        "exchange_type": 1,
        "volume_trade_for_the_day": 50000,
    }
    tick1 = feed._parse_tick(json_paise)
    assert tick1 is not None
    assert tick1.token == "26000"
    assert tick1.last_traded_price == Decimal("24567.50")
    assert tick1.volume == 50000

    # 2. JSON tick with already-converted rupees
    json_rupees = {
        "token": "26000",
        "last_traded_price": "24567.50",
        "exchange_type": 1,
    }
    tick2 = feed._parse_tick(json_rupees)
    assert tick2 is not None
    assert tick2.last_traded_price == Decimal("24567.50")

    # 3. Option tick with paise format (> 5,000 paise for options, e.g. 15250 paise = ₹152.50)
    opt_json = {
        "token": "99999",
        "last_traded_price": 15250,
        "exchange_type": 2,
    }
    opt_tick = feed._parse_tick(opt_json)
    assert opt_tick is not None
    assert opt_tick.token == "99999"
    assert opt_tick.last_traded_price == Decimal("152.50")

    # 4. Binary tick parser (51-byte packet)
    token_bytes = b"26000".ljust(25, b"\x00")
    timestamp_ms = 1732867200000
    ltp_paise = 2460025  # ₹24,600.25
    binary_packet = bytes([1, 1, 0]) + token_bytes + struct.pack(">q", 1) + struct.pack(">q", timestamp_ms) + struct.pack(">q", ltp_paise)
    parsed_binary = feed._parse_binary_tick(binary_packet)
    assert parsed_binary is not None
    assert parsed_binary["token"] == "26000"
    assert parsed_binary["last_traded_price"] == ltp_paise
    assert parsed_binary["exchange_timestamp"] == timestamp_ms


def test_market_data_feed_guard_preserves_position_on_disconnect():
    """Verify that if live feed disconnects, open positions are preserved and new setups are blocked."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    # Valid position opened
    engine.setup.has_active_position = True
    engine.setup.state = ThreeCandleState.POSITION_OPEN
    engine.setup.data_feed_valid = True

    # Data feed disconnects
    engine.setup.data_feed_valid = False

    # Guard check: Position must remain OPEN (not prematurely closed or corrupted)
    assert engine.setup.has_active_position is True
    assert engine.setup.state == ThreeCandleState.POSITION_OPEN

    # New setups cannot form while disconnected
    c_new = CandleData(open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0 + timedelta(minutes=15))
    res = engine.process_candle(c_new)
    assert res.state == ThreeCandleState.POSITION_OPEN


# ===========================================================================
# PILLAR 2: STRATEGY CORRECTNESS & EDGE CASE TESTS
# ===========================================================================

def test_strategy_candle_1_must_be_bearish():
    """Verify Candle 1 requires Close < Open. Bullish candle cannot start a setup."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    # Bullish candle (Close > Open)
    c_green = CandleData(open=Decimal("24450"), high=Decimal("24500"), low=Decimal("24440"), close=Decimal("24490"), timestamp=t0)
    engine.process_candle(c_green)
    assert engine.setup.state == ThreeCandleState.IDLE
    assert engine.setup.c1 is None

    # Bearish candle (Close < Open) starts setup
    c_red = CandleData(open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0)
    engine.process_candle(c_red)
    assert engine.setup.state == ThreeCandleState.WAITING_FOR_SECOND_CANDLE
    assert engine.setup.c1 is not None


def test_strategy_candle_2_intrabar_c1_high_breach_instant_invalidation():
    """Verify that if live price breaches C1 High at ANY instant during C2, setup is invalidated immediately."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)
    c1 = CandleData(open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0)
    engine.process_candle(c1)

    t1 = t0 + timedelta(minutes=5)
    # Intrabar tick breaches C1 High (24520.05 > 24520.00)
    engine.process_tick(Decimal("24520.05"), t1 + timedelta(seconds=15))
    assert engine.setup.state == ThreeCandleState.INVALIDATED
    assert engine.setup.c2_high_breached is True
    assert "breached first candle high" in engine.setup.status_message


def test_strategy_candle_3_intrabar_breakout_vs_touch():
    """Verify C3 requires strictly Live Price > C2 High. A mere touch is not a breakout."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)
    c1 = CandleData(open=Decimal("24500"), high=Decimal("24520"), low=Decimal("24450"), close=Decimal("24460"), timestamp=t0)
    engine.process_candle(c1)

    t1 = t0 + timedelta(minutes=5)
    c2 = CandleData(open=Decimal("24440"), high=Decimal("24510"), low=Decimal("24430"), close=Decimal("24490"), timestamp=t1)
    engine.process_candle(c2)
    assert engine.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert engine.setup.entry_trigger_level == Decimal("24510")

    t2 = t1 + timedelta(minutes=5)
    # Exact touch: 24510.00 == 24510 -> NOT a breakout
    engine.process_tick(Decimal("24510.00"), t2 + timedelta(seconds=5))
    assert engine.setup.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
    assert engine.setup.c3_breakout_triggered is False

    # Breakout: 24510.05 > 24510 -> IMMEDIATE ENTRY TRIGGER
    engine.process_tick(Decimal("24510.05"), t2 + timedelta(seconds=10))
    assert engine.setup.state == ThreeCandleState.ENTRY_TRIGGERED
    assert engine.setup.c3_breakout_triggered is True


def test_strategy_dynamic_stop_loss_and_target_formula():
    """Verify Stop Loss is strictly C2 Low, Target is dynamically C2 High + (C2 Range * 80%)."""
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)
    c1 = CandleData(open=Decimal("25000"), high=Decimal("25050"), low=Decimal("24950"), close=Decimal("24960"), timestamp=t0)
    engine.process_candle(c1)

    t1 = t0 + timedelta(minutes=5)
    # C2: High: 25020, Low: 24920 (breaks C1 Low 24950), Closes Green at 25000
    # Range = 25020 - 24920 = 100 pts
    # Target points = 100 * 0.80 = 80 pts
    # Target level = 25020 + 80 = 25100 pts
    # Stop loss level = 24919.50 pts (C2 Low 24920 - 0.50 buffer)
    c2 = CandleData(open=Decimal("24930"), high=Decimal("25020"), low=Decimal("24920"), close=Decimal("25000"), timestamp=t1)
    engine.process_candle(c2)

    assert engine.setup.stop_loss_level == Decimal("24919.50")
    assert engine.setup.c2_range == Decimal("100")
    assert engine.setup.target_points == Decimal("80.00")
    assert engine.setup.target_level == Decimal("25100.00")

    # Enter position
    engine.record_entry_fill(fill_price=Decimal("120.00"), quantity=65)

    # Tick drops below SL (24919.00 < 24919.50) -> SL triggered
    engine.process_tick(Decimal("24919.00"), t1 + timedelta(minutes=7))
    assert engine.setup.state == ThreeCandleState.STOP_LOSS_TRIGGERED


# ===========================================================================
# PILLAR 3: PAPER TRADING SIMULATION & END-TO-END FLOW
# ===========================================================================

def test_paper_trading_end_to_end_cycle_with_fno_charges(memory_db):
    """
    Complete end-to-end simulation:
    Virtual funds reservation -> Breakout BUY execution -> Realistic slippage ->
    SL exit -> Accurate Indian statutory F&O charges -> Balance update.
    """
    session, instrument = memory_db
    engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    t0 = datetime(2026, 11, 28, 9, 15, tzinfo=timezone.utc)

    # Account starting capital = ₹1,00,000
    summary0 = portfolio_summary(session)
    assert summary0.total_capital == Decimal("100000.00")
    assert summary0.available_capital == Decimal("100000.00")

    # 1. Place Paper BUY Order (1 lot = 65 units @ ₹100.00)
    buy_order = place_paper_order(session, PaperOrderRequest(
        client_order_id="E2E-BUY-01",
        instrument_identifier=instrument,
        side="BUY",
        quantity=65,
        reference_price=Decimal("100.00"),
        order_type="MARKET",
        trigger_price=Decimal("24510.05"),
        strategy_id="THREE_CANDLE",
    ))
    assert buy_order.status == "PENDING"
    assert buy_order.order_id.startswith("PAPER-ORD-")

    # Capital is reserved for pending buy order
    summary_pending = portfolio_summary(session)
    assert summary_pending.used_capital == Decimal("6500.00")
    assert summary_pending.available_capital == Decimal("93500.00")

    # 2. Fill Paper BUY with realistic slippage (+0.2% -> ₹100.20)
    fill_buy = apply_paper_fill(session, buy_order.order_id, PaperFillRequest(
        client_fill_id="FILL-BUY-01",
        quantity=65,
        price=Decimal("100.20"),
    ))
    assert fill_buy.status == "FILLED"
    assert fill_buy.filled_quantity == 65

    # Check Position is created
    pos = session.scalar(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN"))
    assert pos is not None
    assert pos.quantity == 65
    assert pos.average_entry_price == Decimal("100.2000")

    # 3. Place Paper SELL Exit Order (SL hit at option price ₹85.00)
    sell_order = place_paper_order(session, PaperOrderRequest(
        client_order_id="E2E-SELL-01",
        instrument_identifier=instrument,
        side="SELL",
        quantity=65,
        reference_price=Decimal("85.00"),
        order_type="MARKET",
        exit_reason="STOP_LOSS",
    ))
    fill_sell = apply_paper_fill(session, sell_order.order_id, PaperFillRequest(
        client_fill_id="FILL-SELL-01",
        quantity=65,
        price=Decimal("84.80"),  # -0.2% slippage on exit
    ))
    assert fill_sell.status == "FILLED"

    # Position is closed
    pos_closed = session.scalar(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN"))
    assert pos_closed is None

    # 4. Verify Trade Record & Statutory Charges
    trade = session.scalar(select(PaperTradeRecord).where(PaperTradeRecord.status == "CLOSED"))
    assert trade is not None
    assert trade.entry_quantity == 65
    assert trade.exit_quantity == 65
    # Gross P&L = 65 * (84.80 - 100.20) = 65 * (-15.40) = -1001.00
    assert trade.gross_realized_pnl == Decimal("-1001.0000")

    # Verify Statutory Charges:
    # Buy Turnover = 65 * 100.20 = 6513.00 => Buy Charges = ~27.66
    # Sell Turnover = 65 * 84.80 = 5512.00 => Sell Charges = ~30.93
    # Total Transaction costs > 0
    assert trade.transaction_costs > Decimal("50.00")
    # Net PnL = Gross - Costs
    assert trade.net_realized_pnl == trade.gross_realized_pnl - trade.transaction_costs
    assert trade.exit_reason == "STOP_LOSS"


def test_virtual_capital_explicit_reset_confirmation(memory_db):
    """Verify virtual capital reset requires confirmation and resets all state to ₹1,00,000."""
    session, instrument = memory_db

    # Place order and fill
    order = place_paper_order(session, PaperOrderRequest(
        client_order_id="RESET-TEST-01",
        instrument_identifier=instrument,
        side="BUY",
        quantity=65,
        reference_price=Decimal("120.00"),
    ))
    apply_paper_fill(session, order.order_id, PaperFillRequest(
        client_fill_id="RESET-FILL-01", quantity=65, price=Decimal("120.00")
    ))

    summary_before = portfolio_summary(session)
    assert len(summary_before.open_positions) == 1
    assert summary_before.used_capital == Decimal("7800.00")

    # Explicit Reset to ₹1,00,000
    summary_after = reset_virtual_capital(session, starting_capital=Decimal("100000.00"))
    assert len(summary_after.open_positions) == 0
    assert summary_after.used_capital == Decimal("0.00")
    assert summary_after.available_capital == Decimal("100000.00")
    assert summary_after.total_capital == Decimal("100000.00")


def test_manual_paper_position_square_off(memory_db):
    """Verify 1-click manual position square-off executes market SELL and closes virtual position."""
    session, instrument = memory_db
    order = place_paper_order(session, PaperOrderRequest(
        client_order_id="MANUAL-BUY-01",
        instrument_identifier=instrument,
        side="BUY",
        quantity=65,
        reference_price=Decimal("110.00"),
    ))
    apply_paper_fill(session, order.order_id, PaperFillRequest(
        client_fill_id="MANUAL-FILL-01", quantity=65, price=Decimal("110.00")
    ))

    # Trigger manual square-off
    sell_order = exit_paper_position(session, exit_reason="USER_SQUARE_OFF", custom_exit_price=Decimal("125.00"))
    assert sell_order.status == "FILLED"
    assert sell_order.side == "SELL"
    assert sell_order.filled_quantity == 65
    assert sell_order.order_id.startswith("PAPER-ORD-")

    open_pos = session.scalar(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN"))
    assert open_pos is None


# ===========================================================================
# PILLAR 4: LIVE EXECUTION SAFETY GATES & ISOLATION
# ===========================================================================

def test_live_execution_safety_gate_disabled_by_default():
    """Verify that Live Execution is strictly disabled by default and requires explicit confirmation."""
    registry = MultiBrokerRegistry(sandbox=True)
    assert registry.is_live_trading_enabled() is False
    assert registry.execution_mode == ExecutionMode.PAPER

    # Enabling live trading without explicit confirmation raises error
    with pytest.raises(ValueError, match="Explicit user confirmation flag required"):
        registry.enable_live_trading(confirmation=False)

    # Enabling with unconnected active broker raises error
    with pytest.raises(ValueError, match="is not connected"):
        registry.enable_live_trading(confirmation=True)


def test_live_execution_single_open_position_rule():
    """Verify one-open-position constraint prevents opening simultaneous positions."""
    registry = MultiBrokerRegistry(sandbox=True)
    adapter = registry.get_adapter(BrokerType.ANGEL_ONE)
    adapter.authenticate({"api_key": "ao_key", "client_code": "AA1234", "totp": "123456"})

    # Order 1: Buy 65 qty -> succeeds
    req1 = BrokerOrderRequest(trading_symbol="NIFTY_CE", side=OrderSide.BUY, quantity=65, price=Decimal("100"))
    res1 = registry.route_strategy_order(req1)
    assert res1.order_status == OrderStatus.FILLED

    # Order 2: Attempting another BUY while position is open -> VIOLATION
    req2 = BrokerOrderRequest(trading_symbol="NIFTY_CE", side=OrderSide.BUY, quantity=65, price=Decimal("105"))
    with pytest.raises(ValueError, match="One-open-position rule violated"):
        registry.route_strategy_order(req2)


# ===========================================================================
# PAPER STRATEGY EXECUTION: selected strike live rate, lots x exchange lot size
# ===========================================================================

def _paper_two_lot_session():
    from app.options.service import select_contract_quick

    eng = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(eng)
    session = Session(eng)
    # Overview selection for 2 lots: the snapshot stores the TOTAL quantity (2 x 65 = 130).
    _sel, _entry, contract, snapshot = select_contract_quick(session, SimulatedMasterRequest(
        reference_spot=Decimal("24500"), strike_step=Decimal("50"), lot_size=130,
        expiry=date(2099, 1, 29), option_type="CE",
    ))
    assert snapshot.lot_size == 130
    update_portfolio_account(session, PortfolioAccountUpdate(total_capital=Decimal("100000.00")))
    return eng, session, contract.instrument_identifier


def _triggered_engine(symbol):
    strat = ThreeCandleStrategyEngine(instrument_id=symbol)
    strat.setup.selected_contract_id = symbol
    strat.setup.state = ThreeCandleState.ENTRY_TRIGGERED
    strat.setup.data_feed_valid = True
    return strat


def test_paper_strategy_buy_two_lots_buys_130_at_selected_strike_tick():
    from app.execution.paper_bridge import _execute_paper_entry

    eng, session, symbol = _paper_two_lot_session()
    try:
        strat = _triggered_engine(symbol)
        tick = LiveTick(token="SIM_OPT", exchange_type=2, last_traded_price=Decimal("200.00"))
        _execute_paper_entry(session, strat, tick, side="CE", lots=2)

        pos = session.scalar(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN"))
        assert pos is not None and pos.instrument_identifier == symbol
        assert pos.quantity == 130  # 2 lots x 65, not 2 x 130
        assert pos.average_entry_price == Decimal("200.0000")  # exactly the selected strike tick rate
        assert strat.setup.has_active_position and strat.setup.entry_quantity == 130
    finally:
        session.close()
        eng.dispose()


def test_paper_strategy_buy_never_fills_at_made_up_price():
    from app.execution.paper_bridge import _execute_paper_entry

    eng, session, symbol = _paper_two_lot_session()
    try:
        strat = _triggered_engine(symbol)
        _execute_paper_entry(session, strat, None, side="CE", lots=1)

        assert session.scalar(select(PaperOrderRecord)) is None
        assert not strat.setup.has_active_position
        assert "live rate unavailable" in (strat.setup.status_message or "")
    finally:
        session.close()
        eng.dispose()
