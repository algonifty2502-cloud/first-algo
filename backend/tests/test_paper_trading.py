from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.db import Base
from app.execution.models import PaperOrderRecord, PaperPositionRecord, PaperTradeRecord
from app.execution.paper_bridge import handle_strategy_signals
from app.execution.schemas import PaperFillRequest, PaperOrderRequest
from app.execution.service import (
    PaperExecutionError,
    apply_paper_fill,
    exit_paper_position,
    place_paper_order,
)
from app.options.schemas import SimulatedMasterRequest
from app.options.service import build_simulated_master, select_contract
from app.portfolio.schemas import PortfolioAccountUpdate
from app.portfolio.service import (
    calculate_fno_charges,
    portfolio_summary,
    reset_virtual_capital,
    update_portfolio_account,
)
from app.strategy.three_candle_engine import (
    CandleData,
    ThreeCandleSetup,
    ThreeCandleState,
    ThreeCandleStrategyEngine,
)


def init_test_db() -> tuple[object, Session, str]:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    session = Session(engine)
    snapshot_id, _contracts, _snapshot, entries = build_simulated_master(
        session,
        SimulatedMasterRequest(
            reference_spot=Decimal("24000"),
            strike_step=Decimal("50"),
            lot_size=65,
            expiry=date(2099, 1, 29),
        ),
    )
    atm = next(item for item in entries if item.is_atm)
    select_contract(session, snapshot_id, atm.instrument_identifier)
    return engine, session, atm.instrument_identifier


def test_statutory_fno_charges_breakdown() -> None:
    # BUY order of 65 qty @ 100
    # Turnover = 65 * 100 = 6500
    # Brokerage = 20.00
    # STT on buy = 0
    # Txn = 6500 * 0.0005 = 3.25
    # SEBI = 6500 * 0.000001 = 0.01
    # Stamp duty on buy = 6500 * 0.00003 = 0.20
    # GST = 18% of (20.00 + 3.25 + 0.01) = 18% of 23.26 = 4.19
    # Total buy charges = 20 + 0 + 3.25 + 0.01 + 0.20 + 4.19 = 27.65
    buy_charges = calculate_fno_charges("BUY", 65, Decimal("100"))
    assert buy_charges.brokerage == Decimal("20.00")
    assert buy_charges.stt == Decimal("0.00")
    assert buy_charges.exchange_txn == Decimal("3.25")
    assert buy_charges.stamp_duty == Decimal("0.20")
    assert buy_charges.total_charges == Decimal("27.65")

    # SELL order of 65 qty @ 120
    # Turnover = 65 * 120 = 7800
    # Brokerage = 20.00
    # STT on sell = 7800 * 0.001 = 7.80
    # Txn = 7800 * 0.0005 = 3.90
    # SEBI = 7800 * 0.000001 = 0.01
    # Stamp duty on sell = 0
    # GST = 18% of (20 + 3.90 + 0.01) = 18% of 23.91 = 4.30
    # Total sell charges = 20 + 7.80 + 3.90 + 0.01 + 0 + 4.30 = 36.01
    sell_charges = calculate_fno_charges("SELL", 65, Decimal("120"))
    assert sell_charges.brokerage == Decimal("20.00")
    assert sell_charges.stt == Decimal("7.80")
    assert sell_charges.exchange_txn == Decimal("3.90")
    assert sell_charges.stamp_duty == Decimal("0.00")
    assert sell_charges.total_charges == Decimal("36.01")


def test_virtual_capital_reset_and_equity_summary() -> None:
    engine, session, instrument = init_test_db()
    try:
        # Initialize account with 100,000 starting capital
        update_portfolio_account(session, PortfolioAccountUpdate(total_capital=Decimal("100000.00")))
        buy = place_paper_order(session, PaperOrderRequest(
            client_order_id="reset-test-buy",
            instrument_identifier=instrument,
            side="BUY",
            quantity=65,
            reference_price=Decimal("150"),
        ))
        apply_paper_fill(session, buy.order_id, PaperFillRequest(
            client_fill_id="reset-test-fill",
            quantity=65,
            price=Decimal("150"),
        ))
        summary_before = portfolio_summary(session)
        assert len(summary_before.open_positions) == 1
        assert summary_before.used_capital == Decimal("9750.00")

        # Now trigger virtual capital reset
        summary_after = reset_virtual_capital(session, starting_capital=Decimal("100000.00"))
        assert len(summary_after.open_positions) == 0
        assert summary_after.used_capital == Decimal("0.00")
        assert summary_after.available_capital == Decimal("100000.00")
        assert summary_after.total_capital == Decimal("100000.00")
    finally:
        engine.dispose()


def test_manual_paper_position_exit() -> None:
    engine, session, instrument = init_test_db()
    try:
        update_portfolio_account(session, PortfolioAccountUpdate(total_capital=Decimal("100000.00")))
        buy = place_paper_order(session, PaperOrderRequest(
            client_order_id="manual-exit-test-buy",
            instrument_identifier=instrument,
            side="BUY",
            quantity=65,
            reference_price=Decimal("100"),
        ))
        apply_paper_fill(session, buy.order_id, PaperFillRequest(
            client_fill_id="manual-exit-test-fill",
            quantity=65,
            price=Decimal("100"),
        ))
        open_pos = session.scalar(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN"))
        assert open_pos is not None

        # Execute manual exit
        sell_order = exit_paper_position(session, exit_reason="MANUAL_CLOSE", custom_exit_price=Decimal("130"))
        assert sell_order.status == "FILLED"
        assert sell_order.side == "SELL"
        assert sell_order.filled_quantity == 65
        assert sell_order.order_id.startswith("PAPER-ORD-")

        # Position should now be CLOSED
        open_pos_after = session.scalar(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN"))
        assert open_pos_after is None
    finally:
        engine.dispose()
