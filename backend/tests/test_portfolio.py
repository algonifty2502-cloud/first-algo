from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import Base
from app.execution.schemas import PaperFillRequest, PaperOrderRequest
from app.execution.service import apply_paper_fill, place_paper_order
from app.market_data.models import CandleRecord
from app.options.schemas import SimulatedMasterRequest
from app.options.service import build_simulated_master, select_contract
from app.portfolio.schemas import PortfolioAccountUpdate
from app.portfolio.service import portfolio_summary, update_portfolio_account


def setup_selected_contract(session: Session) -> str:
    snapshot_id, _contracts, _snapshot, entries = build_simulated_master(
        session,
        SimulatedMasterRequest(
            reference_spot=Decimal("24000"),
            strike_step=Decimal("50"),
            lot_size=25,
            expiry=date(2099, 1, 29),
        ),
    )
    atm = next(item for item in entries if item.is_atm)
    select_contract(session, snapshot_id, atm.instrument_identifier)
    return atm.instrument_identifier


def test_empty_portfolio_is_unconfigured_and_honest_about_missing_marks() -> None:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            summary = portfolio_summary(session)
    finally:
        engine.dispose()

    assert summary.total_capital is None
    assert summary.available_capital is None
    assert summary.used_capital == 0
    assert summary.open_positions == []
    assert summary.realized_pnl == 0
    assert summary.unrealized_pnl is None
    assert summary.cost_estimate_configured is False
    assert summary.win_rate_pct is None


def test_capital_reservation_and_cost_adjusted_trade_pnl() -> None:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            instrument = setup_selected_contract(session)
            update_portfolio_account(session, PortfolioAccountUpdate(
                total_capital=Decimal("10000"),
                brokerage_per_order=Decimal("20"),
                transaction_cost_pct=Decimal("0.5"),
            ))
            buy = place_paper_order(session, PaperOrderRequest(
                client_order_id="portfolio-buy",
                instrument_identifier=instrument,
                side="BUY",
                quantity=25,
                reference_price=Decimal("100"),
            ))
            pending = portfolio_summary(session)
            apply_paper_fill(session, buy.order_id, PaperFillRequest(
                client_fill_id="portfolio-buy-fill", quantity=25, price=Decimal("100")
            ))
            session.add(CandleRecord(
                instrument_id=instrument,
                timestamp=datetime(2025, 1, 3, 8, 0, tzinfo=timezone.utc),
                timeframe_minutes=1,
                open=Decimal("110"), high=Decimal("111"), low=Decimal("109"),
                close=Decimal("110"), volume=100, source="simulated",
            ))
            session.commit()
            open_summary = portfolio_summary(session)
            sell = place_paper_order(session, PaperOrderRequest(
                client_order_id="portfolio-sell",
                instrument_identifier=instrument,
                side="SELL",
                quantity=25,
                reference_price=Decimal("120"),
            ))
            apply_paper_fill(session, sell.order_id, PaperFillRequest(
                client_fill_id="portfolio-sell-fill", quantity=25, price=Decimal("120")
            ))
            closed = portfolio_summary(session)
    finally:
        engine.dispose()

    assert pending.used_capital == Decimal("2500.00")
    assert pending.available_capital == Decimal("7500.00")
    assert open_summary.open_positions[0].quantity == 25
    assert open_summary.unrealized_pnl == Decimal("250.0000")
    assert open_summary.brokerage_and_cost_estimate == Decimal("32.50")
    assert closed.total_capital == Decimal("10000.00")
    assert closed.available_capital == Decimal("10000.00")
    assert closed.used_capital == Decimal("0.00")
    assert closed.closed_positions == 1
    assert closed.realized_gross_pnl == Decimal("500.0000")
    assert closed.brokerage_and_cost_estimate == Decimal("67.50")
    assert closed.realized_pnl == Decimal("432.5000")
    assert closed.daily_pnl == Decimal("432.5000")
    assert closed.winning_trades == 1
    assert closed.losing_trades == 0
    assert closed.win_rate_pct == Decimal("100.00")
    assert closed.cost_estimate_configured is True
