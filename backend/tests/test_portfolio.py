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


def test_win_rate_resets_on_first_day_of_month_ist(monkeypatch) -> None:
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    import app.portfolio.service as portfolio_service
    from app.execution.models import PaperOrderRecord, PaperPositionRecord, PaperTradeRecord

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = datetime(2026, 12, 7, 10, 0, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
            return fixed.astimezone(tz) if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setattr(portfolio_service, "datetime", _FixedDatetime)

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)

    try:
        with Session(engine) as session:
            ord1 = PaperOrderRecord(
                order_id="winrate-ord-1",
                client_order_id="winrate-cid-1",
                instrument_identifier="NIFTY03DEC2625800CE",
                side="BUY",
                requested_quantity=65,
                filled_quantity=65,
                average_fill_price=Decimal("100"),
                reference_price=Decimal("100"),
                status="FILLED",
            )
            ord2 = PaperOrderRecord(
                order_id="winrate-ord-2",
                client_order_id="winrate-cid-2",
                instrument_identifier="NIFTY08DEC2625900CE",
                side="BUY",
                requested_quantity=65,
                filled_quantity=65,
                average_fill_price=Decimal("100"),
                reference_price=Decimal("100"),
                status="FILLED",
            )
            session.add_all([ord1, ord2])
            session.flush()

            pos1 = PaperPositionRecord(
                instrument_identifier="NIFTY03DEC2625800CE",
                opening_order_id=ord1.order_id,
                quantity=65,
                average_entry_price=Decimal("100"),
                stop_loss_price=Decimal("90"),
                target_price=Decimal("120"),
                status="CLOSED",
            )
            pos2 = PaperPositionRecord(
                instrument_identifier="NIFTY08DEC2625900CE",
                opening_order_id=ord2.order_id,
                quantity=65,
                average_entry_price=Decimal("100"),
                stop_loss_price=Decimal("90"),
                target_price=Decimal("120"),
                status="CLOSED",
            )
            session.add_all([pos1, pos2])
            session.flush()

            # Closed on 2026-11-30 23:59:59 IST (18:29:59 UTC) -> prior month, must NOT affect Dec win rate
            # Closed on 2026-12-01 00:00:00 IST (18:30:00 UTC) -> Dec 1st, must be counted
            session.add_all([
                PaperTradeRecord(
                    position_id=pos1.id,
                    instrument_identifier="NIFTY03DEC2625800CE",
                    entry_quantity=65,
                    exit_quantity=65,
                    average_entry_price=Decimal("100"),
                    average_exit_price=Decimal("80"),
                    gross_realized_pnl=Decimal("-1300"),
                    transaction_costs=Decimal("50"),
                    net_realized_pnl=Decimal("-1350"),
                    status="CLOSED",
                    closed_at=datetime(2026, 11, 30, 18, 29, 59, tzinfo=timezone.utc),
                ),
                PaperTradeRecord(
                    position_id=pos2.id,
                    instrument_identifier="NIFTY08DEC2625900CE",
                    entry_quantity=65,
                    exit_quantity=65,
                    average_entry_price=Decimal("100"),
                    average_exit_price=Decimal("120"),
                    gross_realized_pnl=Decimal("1300"),
                    transaction_costs=Decimal("50"),
                    net_realized_pnl=Decimal("1250"),
                    status="CLOSED",
                    closed_at=datetime(2026, 11, 30, 18, 30, 0, tzinfo=timezone.utc),
                ),
            ])
            session.commit()

            summary = portfolio_summary(session)
            assert summary.winning_trades == 1
            assert summary.losing_trades == 0
            assert summary.win_rate_pct == Decimal("100.00")

        # Simulate rolling to Jan 1st 2027 00:00:01 IST -> Win rate resets cleanly
        class _JanFirstDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                fixed = datetime(2027, 1, 1, 0, 0, 1, tzinfo=ZoneInfo("Asia/Kolkata"))
                return fixed.astimezone(tz) if tz is not None else fixed.replace(tzinfo=None)

        monkeypatch.setattr(portfolio_service, "datetime", _JanFirstDatetime)
        with Session(engine) as session:
            jan_summary = portfolio_summary(session)
            assert jan_summary.winning_trades == 0
            assert jan_summary.losing_trades == 0
            assert jan_summary.break_even_trades == 0
            assert jan_summary.win_rate_pct is None
    finally:
        engine.dispose()


def test_pnl_history_groups_stored_trades_by_ist_day() -> None:
    from app.execution.models import PaperOrderRecord, PaperPositionRecord, PaperTradeRecord
    from app.portfolio.service import pnl_history

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            assert pnl_history(session)["days"] == []

            def _trade(n: int, closed_utc: datetime, net: str, gross: str, costs: str, status: str = "CLOSED") -> None:
                order = PaperOrderRecord(
                    order_id=f"hist-ord-{n}", client_order_id=f"hist-cid-{n}",
                    instrument_identifier="NIFTY15DEC2625800CE", side="BUY",
                    requested_quantity=65, filled_quantity=65, average_fill_price=Decimal("100"),
                    reference_price=Decimal("100"), status="FILLED",
                )
                session.add(order)
                session.flush()
                pos = PaperPositionRecord(
                    instrument_identifier="NIFTY15DEC2625800CE", opening_order_id=order.order_id, quantity=65,
                    average_entry_price=Decimal("100"), stop_loss_price=Decimal("90"),
                    target_price=Decimal("120"), status="CLOSED",
                )
                session.add(pos)
                session.flush()
                session.add(PaperTradeRecord(
                    position_id=pos.id, instrument_identifier="NIFTY15DEC2625800CE", entry_quantity=65,
                    exit_quantity=65, average_entry_price=Decimal("100"), average_exit_price=Decimal("110"),
                    gross_realized_pnl=Decimal(gross), transaction_costs=Decimal(costs),
                    net_realized_pnl=Decimal(net), exit_reason="TARGET", status=status,
                    opened_at=closed_utc, closed_at=None if status == "OPEN" else closed_utc,
                ))

            # 15 Dec 2026: 10:00 IST and 15:00 IST. 14 Dec 2026 IST: 23:00 UTC on 13 Dec = 04:30 IST on 14 Dec.
            _trade(1, datetime(2026, 12, 15, 4, 30, tzinfo=timezone.utc), "600.50", "650.00", "49.50")
            _trade(2, datetime(2026, 12, 15, 9, 30, tzinfo=timezone.utc), "-200.25", "-150.00", "50.25")
            _trade(3, datetime(2026, 12, 13, 23, 0, tzinfo=timezone.utc), "100.00", "130.00", "30.00")
            _trade(4, datetime(2026, 12, 15, 9, 40, tzinfo=timezone.utc), "0", "0", "0", status="OPEN")
            session.commit()

            hist = pnl_history(session)
    finally:
        engine.dispose()

    assert [d["date"] for d in hist["days"]] == ["2026-12-15", "2026-12-14"]  # newest first, IST days
    d15, d14 = hist["days"]
    assert (d15["trades"], d15["wins"], d15["losses"]) == (2, 1, 1)
    assert (d15["gross"], d15["costs"], d15["net"]) == ("500.00", "99.75", "400.25")
    assert [t["net"] for t in d15["items"]] == ["-200.25", "600.50"]  # latest trade first
    assert d14["net"] == "100.00" and d14["trades"] == 1
    assert hist["totals"] == {"trades": 3, "wins": 2, "losses": 1, "gross": "630.00", "costs": "129.75", "net": "500.25"}
    assert hist["today_reset"] is None
