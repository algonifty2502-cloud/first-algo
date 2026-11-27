from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import Base
from app.execution.models import PaperPositionRecord, PaperTradeRecord
from app.execution.schemas import PaperFillRequest, PaperOrderRequest
from app.execution.service import (
    PaperExecutionError,
    apply_paper_fill,
    cancel_paper_order,
    monitor_position,
    place_paper_order,
    reject_paper_order,
)
from app.options.schemas import SimulatedMasterRequest
from app.options.service import build_simulated_master, select_contract


def configured_db() -> tuple[object, Session, str]:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    session = Session(engine)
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
    return engine, session, atm.instrument_identifier


def buy_request(instrument: str, order_id: str = "buy-1", quantity: int = 50) -> PaperOrderRequest:
    return PaperOrderRequest(
        client_order_id=order_id,
        instrument_identifier=instrument,
        side="BUY",
        quantity=quantity,
        reference_price=Decimal("100"),
    )


def test_partial_fills_use_weighted_average_and_allow_unlimited_sequential_trades() -> None:
    engine, session, instrument = configured_db()
    try:
        order = place_paper_order(session, buy_request(instrument))
        duplicate_order = place_paper_order(session, buy_request(instrument))
        assert duplicate_order.order_id == order.order_id
        assert order.status == "PENDING"

        partial = apply_paper_fill(
            session, order.order_id,
            PaperFillRequest(client_fill_id="buy-fill-1", quantity=25, price=Decimal("100")),
        )
        duplicate_fill = apply_paper_fill(
            session, order.order_id,
            PaperFillRequest(client_fill_id="buy-fill-1", quantity=25, price=Decimal("100")),
        )
        position = session.query(PaperPositionRecord).filter_by(status="OPEN").one()
        assert partial.status == "PARTIALLY_FILLED"
        assert duplicate_fill.filled_quantity == 25
        assert position.quantity == 25
        assert position.average_entry_price == Decimal("100")
        assert position.stop_loss_price == Decimal("90.0000")
        assert position.target_price == Decimal("120.0000")

        filled = apply_paper_fill(
            session, order.order_id,
            PaperFillRequest(client_fill_id="buy-fill-2", quantity=25, price=Decimal("110")),
        )
        assert filled.status == "FILLED"
        assert filled.average_fill_price == Decimal("105.0000")
        assert position.quantity == 50
        assert position.average_entry_price == Decimal("105.0000")
        assert position.stop_loss_price == Decimal("94.5000")
        assert position.target_price == Decimal("126.0000")

        first_sell = place_paper_order(session, PaperOrderRequest(
            client_order_id="sell-1", instrument_identifier=instrument,
            side="SELL", quantity=20, reference_price=Decimal("125"),
        ))
        apply_paper_fill(
            session, first_sell.order_id,
            PaperFillRequest(client_fill_id="sell-fill-1", quantity=20, price=Decimal("125")),
        )
        assert position.quantity == 30

        final_sell = place_paper_order(session, PaperOrderRequest(
            client_order_id="sell-2", instrument_identifier=instrument,
            side="SELL", quantity=30, reference_price=Decimal("120"),
        ))
        apply_paper_fill(
            session, final_sell.order_id,
            PaperFillRequest(client_fill_id="sell-fill-2", quantity=30, price=Decimal("120")),
        )
        position = session.query(PaperPositionRecord).filter_by(id=position.id).one()
        trade = session.query(PaperTradeRecord).filter_by(position_id=position.id).one()
        next_trade = place_paper_order(session, buy_request(instrument, "buy-2", 25))
        position_status = position.status
        position_quantity = position.quantity
        trade_status = trade.status
        average_exit_price = trade.average_exit_price
        realized_pnl = trade.gross_realized_pnl
        next_trade_status = next_trade.status
    finally:
        session.close()
        engine.dispose()

    assert position_status == "CLOSED"
    assert position_quantity == 0
    assert trade_status == "CLOSED"
    assert average_exit_price == Decimal("122.0000")
    assert realized_pnl == Decimal("850.0000")
    assert next_trade_status == "PENDING"


def test_stop_and_target_monitor_create_pending_exit_without_assuming_fill() -> None:
    engine, session, instrument = configured_db()
    now = datetime(2025, 1, 3, 8, 0, tzinfo=timezone.utc)
    try:
        order = place_paper_order(session, buy_request(instrument, "monitor-buy", 25))
        apply_paper_fill(
            session, order.order_id,
            PaperFillRequest(client_fill_id="monitor-entry", quantity=25, price=Decimal("100")),
        )
        watching = monitor_position(session, instrument, Decimal("110"), now)
        triggered = monitor_position(session, instrument, Decimal("120"), now)
        position = session.query(PaperPositionRecord).filter_by(status="OPEN").one()
        triggered_status = triggered.pending_exit_order.status
        position_quantity = position.quantity
    finally:
        session.close()
        engine.dispose()

    assert watching.status == "watching"
    assert triggered.exit_reason == "profit_target"
    assert triggered.status == "exit_pending"
    assert triggered_status == "PENDING"
    assert position_quantity == 25


def test_stop_loss_monitor_creates_pending_sell_order() -> None:
    engine, session, instrument = configured_db()
    now = datetime(2025, 1, 3, 8, 0, tzinfo=timezone.utc)
    try:
        order = place_paper_order(session, buy_request(instrument, "stop-buy", 25))
        apply_paper_fill(
            session, order.order_id,
            PaperFillRequest(client_fill_id="stop-entry", quantity=25, price=Decimal("100")),
        )
        result = monitor_position(session, instrument, Decimal("90"), now)
    finally:
        session.close()
        engine.dispose()

    assert result.exit_reason == "stop_loss"
    assert result.status == "exit_pending"
    assert result.pending_exit_order.side == "SELL"
    assert result.pending_exit_order.status == "PENDING"


def test_remaining_entry_fill_after_partial_exit_keeps_cost_basis_consistent() -> None:
    engine, session, instrument = configured_db()
    try:
        order = place_paper_order(session, buy_request(instrument, "partial-reentry", 100))
        apply_paper_fill(
            session, order.order_id,
            PaperFillRequest(client_fill_id="partial-entry-1", quantity=50, price=Decimal("100")),
        )
        sell = place_paper_order(session, PaperOrderRequest(
            client_order_id="partial-entry-exit", instrument_identifier=instrument,
            side="SELL", quantity=25, reference_price=Decimal("110"),
        ))
        apply_paper_fill(
            session, sell.order_id,
            PaperFillRequest(client_fill_id="partial-entry-exit-fill", quantity=25, price=Decimal("110")),
        )
        apply_paper_fill(
            session, order.order_id,
            PaperFillRequest(client_fill_id="partial-entry-2", quantity=50, price=Decimal("120")),
        )
        position = session.query(PaperPositionRecord).filter_by(status="OPEN").one()
        trade = session.query(PaperTradeRecord).filter_by(position_id=position.id).one()
        values = (position.quantity, position.average_entry_price, trade.entry_quantity,
                  trade.average_entry_price, trade.gross_realized_pnl)
    finally:
        session.close()
        engine.dispose()

    assert values == (
        75,
        Decimal("113.3333"),
        100,
        Decimal("110.0000"),
        Decimal("250.0000"),
    )


def test_rejected_cancelled_and_duplicate_fills_have_safe_lifecycle_rules() -> None:
    engine, session, instrument = configured_db()
    try:
        wrong_contract = place_paper_order(session, buy_request("NOT-SELECTED", "wrong-contract", 25))
        wrong_size = place_paper_order(session, buy_request(instrument, "wrong-size", 10))
        sell_without_position = place_paper_order(session, PaperOrderRequest(
            client_order_id="sell-no-position", instrument_identifier=instrument,
            side="SELL", quantity=25, reference_price=Decimal("100"),
        ))
        order = place_paper_order(session, buy_request(instrument, "cancel-me", 25))
        cancelled = cancel_paper_order(session, order.order_id)
        to_reject = place_paper_order(session, buy_request(instrument, "reject-me", 25))
        with pytest.raises(PaperExecutionError, match="cannot fill"):
            apply_paper_fill(
                session, order.order_id,
                PaperFillRequest(client_fill_id="cancelled-fill", quantity=25, price=Decimal("100")),
            )
        rejected = reject_paper_order(session, to_reject.order_id, "simulated exchange rejection")
        order_statuses = (wrong_contract.status, wrong_size.status, sell_without_position.status)
        cancelled_status = cancelled.status
        rejected_status = rejected.status
    finally:
        session.close()
        engine.dispose()

    assert order_statuses == ("REJECTED", "REJECTED", "REJECTED")
    assert cancelled_status == "CANCELLED"
    assert rejected_status == "REJECTED"
