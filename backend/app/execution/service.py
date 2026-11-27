from datetime import datetime, time, timezone
from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.audit.service import record_event
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.execution.models import (
    PaperFillRecord,
    PaperOrderRecord,
    PaperPositionRecord,
    PaperTradeRecord,
)
from app.execution.schemas import PaperFillRequest, PaperOrderRequest, PositionMonitorResult
from app.options.service import get_selected_contract
from app.portfolio.service import estimate_fill_cost
from app.risk.engine import calculate_fill_brackets, daily_loss_limit_hit, exit_reason, square_off_due
from app.risk.service import read_risk_settings

MARKET_TZ = ZoneInfo("Asia/Kolkata")
PENDING_STATUSES = ("PENDING", "PARTIALLY_FILLED")


class PaperExecutionError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _reject_order(db: Session, order: PaperOrderRecord, reason: str) -> PaperOrderRecord:
    order.status = "REJECTED"
    order.rejection_reason = reason[:240]
    record_event(db, category="paper_execution", event="order_rejected", severity="WARNING",
                 message=reason[:300], instrument_identifier=order.instrument_identifier,
                 details={"order_id": order.order_id, "side": order.side})
    db.commit()
    db.refresh(order)
    return order


def place_paper_order(db: Session, request: PaperOrderRequest) -> PaperOrderRecord:
    existing = db.scalar(select(PaperOrderRecord).where(
        PaperOrderRecord.client_order_id == request.client_order_id
    ))
    if existing:
        return existing

    order = PaperOrderRecord(
        order_id=str(uuid4()),
        client_order_id=request.client_order_id,
        instrument_identifier=request.instrument_identifier,
        side=request.side,
        requested_quantity=request.quantity,
        reference_price=request.reference_price,
        status="PENDING",
    )
    db.add(order)
    db.flush()

    selected = get_selected_contract(db)
    if selected is None or selected[2].instrument_identifier != request.instrument_identifier:
        return _reject_order(db, order, "contract is not the selected contract for this session")
    selected_contract = selected[2]
    lot_size = selected[3].lot_size
    if request.side == "BUY" and request.quantity % lot_size != 0:
        return _reject_order(db, order, "order quantity must be a whole number of lots")

    open_position = db.scalar(
        select(PaperPositionRecord)
        .where(PaperPositionRecord.status == "OPEN")
        .with_for_update()
    )
    if request.side == "BUY":
        risk_settings = read_risk_settings(db)
        if risk_settings.emergency_stop:
            return _reject_order(db, order, "emergency stop is active")
        if open_position is not None:
            return _reject_order(db, order, "maximum simultaneous open positions reached")
        pending_buy = db.scalar(select(PaperOrderRecord.order_id).where(
            PaperOrderRecord.side == "BUY",
            PaperOrderRecord.status.in_(PENDING_STATUSES),
            PaperOrderRecord.order_id != order.order_id,
        ).limit(1))
        if pending_buy:
            return _reject_order(db, order, "another BUY order is pending")
        daily_net_pnl = _daily_net_pnl(db)
        if daily_loss_limit_hit(daily_net_pnl, risk_settings):
            return _reject_order(db, order, "daily maximum loss reached")
    else:
        if open_position is None or open_position.instrument_identifier != request.instrument_identifier:
            return _reject_order(db, order, "no matching open position to close")
        reserved = db.scalar(select(func.coalesce(func.sum(
            PaperOrderRecord.requested_quantity - PaperOrderRecord.filled_quantity
        ), 0)).where(
            PaperOrderRecord.side == "SELL",
            PaperOrderRecord.status.in_(PENDING_STATUSES),
            PaperOrderRecord.instrument_identifier == request.instrument_identifier,
            PaperOrderRecord.order_id != order.order_id,
        )) or 0
        if request.quantity > open_position.quantity - reserved:
            return _reject_order(db, order, "SELL quantity exceeds unreserved open position quantity")

    record_event(db, category="paper_execution", event="order_pending",
                 message=f"Paper {order.side} order entered pending state",
                 instrument_identifier=order.instrument_identifier,
                 details={"order_id": order.order_id, "quantity": order.requested_quantity})
    db.commit()
    db.refresh(order)
    return order


def _daily_net_pnl(db: Session) -> Decimal:
    start = datetime.combine(datetime.now(MARKET_TZ).date(), time.min, tzinfo=MARKET_TZ).astimezone(timezone.utc)
    value = db.scalar(select(func.coalesce(func.sum(PaperTradeRecord.net_realized_pnl), 0)).where(
        PaperTradeRecord.closed_at.is_not(None),
        PaperTradeRecord.closed_at >= start,
    ))
    return Decimal(value or 0)


def apply_paper_fill(db: Session, order_id: str, fill: PaperFillRequest) -> PaperOrderRecord:
    order = db.scalar(
        select(PaperOrderRecord).where(PaperOrderRecord.order_id == order_id).with_for_update()
    )
    if order is None:
        raise PaperExecutionError("paper order not found")

    duplicate_fill = db.scalar(select(PaperFillRecord).where(
        PaperFillRecord.client_fill_id == fill.client_fill_id
    ))
    if duplicate_fill:
        if duplicate_fill.order_id == order_id:
            return order
        raise PaperExecutionError("client fill id has already been used by another order")

    if order.status not in PENDING_STATUSES:
        raise PaperExecutionError(f"cannot fill an order in {order.status} state")
    remaining = order.requested_quantity - order.filled_quantity
    if fill.quantity > remaining:
        raise PaperExecutionError("fill quantity exceeds the remaining order quantity")

    if order.side == "BUY":
        trade = _apply_buy_fill(db, order, fill)
    else:
        trade = _apply_sell_fill(db, order, fill)
    estimated_cost = estimate_fill_cost(db, order, fill.quantity, fill.price)
    trade.transaction_costs += estimated_cost
    trade.net_realized_pnl = trade.gross_realized_pnl - trade.transaction_costs

    previous_filled = order.filled_quantity
    next_filled = previous_filled + fill.quantity
    if previous_filled == 0:
        order.average_fill_price = fill.price
    else:
        order.average_fill_price = (
            (order.average_fill_price * previous_filled + fill.price * fill.quantity)
            / Decimal(next_filled)
        ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    order.filled_quantity = next_filled
    order.status = "FILLED" if next_filled == order.requested_quantity else "PARTIALLY_FILLED"
    db.add(PaperFillRecord(
        order_id=order_id,
        client_fill_id=fill.client_fill_id,
        quantity=fill.quantity,
        price=fill.price,
        estimated_cost=estimated_cost,
    ))
    record_event(db, category="paper_execution", event="order_fill",
                 message=f"Paper {order.side} order received an explicit fill",
                 instrument_identifier=order.instrument_identifier,
                 details={"order_id": order.order_id, "quantity": fill.quantity,
                          "price": str(fill.price), "status": order.status})
    db.commit()
    db.refresh(order)
    return order


def _apply_buy_fill(db: Session, order: PaperOrderRecord, fill: PaperFillRequest) -> PaperTradeRecord:
    position = db.scalar(
        select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN").with_for_update()
    )
    if position is not None and position.opening_order_id != order.order_id:
        raise PaperExecutionError("another position is already open")

    if position is None:
        brackets = calculate_fill_brackets(fill.price)
        position = PaperPositionRecord(
            slot_id=1,
            instrument_identifier=order.instrument_identifier,
            opening_order_id=order.order_id,
            quantity=fill.quantity,
            average_entry_price=fill.price,
            stop_loss_price=brackets.stop_loss_price,
            target_price=brackets.target_price,
            status="OPEN",
        )
        db.add(position)
        db.flush()
        trade = PaperTradeRecord(
            position_id=position.id,
            instrument_identifier=order.instrument_identifier,
            entry_quantity=fill.quantity,
            exit_quantity=0,
            average_entry_price=fill.price,
            average_exit_price=None,
            gross_realized_pnl=Decimal("0"),
            transaction_costs=Decimal("0"),
            net_realized_pnl=Decimal("0"),
            status="OPEN",
        )
        db.add(trade)
        return trade

    old_quantity = position.quantity
    new_quantity = old_quantity + fill.quantity
    average_entry = (
        (position.average_entry_price * old_quantity + fill.price * fill.quantity)
        / Decimal(new_quantity)
    ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    brackets = calculate_fill_brackets(average_entry)
    position.quantity = new_quantity
    position.average_entry_price = average_entry
    position.stop_loss_price = brackets.stop_loss_price
    position.target_price = brackets.target_price
    trade = db.scalar(select(PaperTradeRecord).where(PaperTradeRecord.position_id == position.id))
    old_entry_quantity = trade.entry_quantity
    trade.entry_quantity = old_entry_quantity + fill.quantity
    trade.average_entry_price = (
        (trade.average_entry_price * old_entry_quantity + fill.price * fill.quantity)
        / Decimal(trade.entry_quantity)
    ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return trade


def _apply_sell_fill(db: Session, order: PaperOrderRecord, fill: PaperFillRequest) -> PaperTradeRecord:
    position = db.scalar(
        select(PaperPositionRecord)
        .where(PaperPositionRecord.status == "OPEN")
        .with_for_update()
    )
    if position is None or position.instrument_identifier != order.instrument_identifier:
        raise PaperExecutionError("no matching open position to close")
    if fill.quantity > position.quantity:
        raise PaperExecutionError("fill quantity exceeds the open position quantity")
    trade = db.scalar(select(PaperTradeRecord).where(PaperTradeRecord.position_id == position.id))
    old_exit_quantity = trade.exit_quantity
    next_exit_quantity = old_exit_quantity + fill.quantity
    if old_exit_quantity == 0:
        trade.average_exit_price = fill.price
    else:
        trade.average_exit_price = (
            (trade.average_exit_price * old_exit_quantity + fill.price * fill.quantity)
            / Decimal(next_exit_quantity)
        ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    trade.exit_quantity = next_exit_quantity
    trade.gross_realized_pnl += (fill.price - position.average_entry_price) * fill.quantity
    trade.net_realized_pnl = trade.gross_realized_pnl - trade.transaction_costs
    position.quantity -= fill.quantity
    if position.quantity == 0:
        now = _now()
        position.status = "CLOSED"
        position.closed_at = now
        trade.status = "CLOSED"
        trade.closed_at = now
    return trade


def cancel_paper_order(db: Session, order_id: str) -> PaperOrderRecord:
    order = db.get(PaperOrderRecord, order_id)
    if order is None:
        raise PaperExecutionError("paper order not found")
    if order.status not in PENDING_STATUSES:
        raise PaperExecutionError(f"cannot cancel an order in {order.status} state")
    order.status = "CANCELLED"
    record_event(db, category="paper_execution", event="order_cancelled",
                 message="Pending paper order cancelled",
                 instrument_identifier=order.instrument_identifier,
                 details={"order_id": order.order_id})
    db.commit()
    db.refresh(order)
    return order


def reject_paper_order(db: Session, order_id: str, reason: str) -> PaperOrderRecord:
    order = db.get(PaperOrderRecord, order_id)
    if order is None:
        raise PaperExecutionError("paper order not found")
    if order.status not in PENDING_STATUSES:
        raise PaperExecutionError(f"cannot reject an order in {order.status} state")
    return _reject_order(db, order, reason)


def monitor_position(
    db: Session,
    instrument_identifier: str,
    mark_price: Decimal,
    now: datetime | None = None,
) -> PositionMonitorResult:
    position = db.scalar(select(PaperPositionRecord).where(
        PaperPositionRecord.instrument_identifier == instrument_identifier,
        PaperPositionRecord.status == "OPEN",
    ))
    if position is None:
        return PositionMonitorResult(
            instrument_identifier=instrument_identifier,
            exit_reason=None,
            pending_exit_order=None,
            status="no_position",
        )

    from app.risk.schemas import FillBrackets

    reason = exit_reason(mark_price, FillBrackets(
        average_fill_price=position.average_entry_price,
        stop_loss_price=position.stop_loss_price,
        target_price=position.target_price,
    ))
    settings = read_risk_settings(db)
    if reason is None and settings.emergency_stop:
        reason = "emergency_stop"
    if reason is None and square_off_due(now or _now(), settings.square_off_time):
        reason = "intraday_square_off"
    if reason is None:
        return PositionMonitorResult(
            instrument_identifier=instrument_identifier,
            exit_reason=None,
            pending_exit_order=None,
            status="watching",
        )

    existing_exit = db.scalar(select(PaperOrderRecord).where(
        PaperOrderRecord.side == "SELL",
        PaperOrderRecord.status.in_(PENDING_STATUSES),
        PaperOrderRecord.instrument_identifier == instrument_identifier,
    ).order_by(PaperOrderRecord.created_at.desc()).limit(1))
    if existing_exit is not None:
        return PositionMonitorResult(
            instrument_identifier=instrument_identifier,
            exit_reason=reason,
            pending_exit_order=existing_exit,
            status="exit_pending",
        )

    client_order_id = f"AUTO-EXIT-{position.id}-{reason}"
    request = PaperOrderRequest(
        client_order_id=client_order_id,
        instrument_identifier=instrument_identifier,
        side="SELL",
        quantity=position.quantity,
        reference_price=mark_price,
    )
    order = place_paper_order(db, request)
    return PositionMonitorResult(
        instrument_identifier=instrument_identifier,
        exit_reason=reason,
        pending_exit_order=order,
        status="exit_pending",
    )
