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
from app.market_data.models import CandleRecord
from app.options.models import OptionContractRecord
from app.options.service import get_selected_contract
from app.portfolio.service import calculate_fno_charges, estimate_fill_cost
from app.risk.engine import calculate_fill_brackets, daily_loss_limit_hit, exit_reason, square_off_due
from app.risk.service import read_risk_settings

MARKET_TZ = ZoneInfo("Asia/Kolkata")
PENDING_STATUSES = ("PENDING", "PARTIALLY_FILLED")


class PaperExecutionError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _slot_for_instrument(instrument_identifier: str) -> int:
    return 2 if instrument_identifier.strip().upper().endswith("PE") else 1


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
        order_id=f"PAPER-ORD-{uuid4().hex[:16].upper()}",
        client_order_id=request.client_order_id,
        instrument_identifier=request.instrument_identifier,
        side=request.side,
        requested_quantity=request.quantity,
        reference_price=request.reference_price,
        order_type=request.order_type or "MARKET",
        trigger_price=request.trigger_price,
        strategy_id=request.strategy_id or "THREE_CANDLE",
        broker_reference=request.broker_reference or "PAPER_MODE",
        exit_reason=request.exit_reason,
        status="PENDING",
    )
    db.add(order)
    db.flush()

    selected = get_selected_contract(db)
    lot_size: int | None = None
    if order.strategy_id in ("THREE_CANDLE_CE", "THREE_CANDLE_PE") and db.get(
        OptionContractRecord, request.instrument_identifier
    ) is not None:
        # Strategy orders are sized as lots x exchange lot size; validate against that lot size
        # (the selection snapshot holds the total quantity, not the per-lot size).
        from app.execution.paper_bridge import paper_lot_size

        lot_size = paper_lot_size(request.instrument_identifier)
    elif selected is not None and selected[2].instrument_identifier == request.instrument_identifier:
        lot_size = selected[3].lot_size

    # A closing SELL must always be allowed for any open position (square-off / emergency stop),
    # even when that contract is no longer the session's selected contract. The open-position
    # match and quantity checks below still apply.
    if lot_size is None and request.side != "SELL":
        return _reject_order(db, order, "contract is not the selected contract for this session")
    if request.side == "BUY" and request.quantity % lot_size != 0:
        return _reject_order(db, order, "order quantity must be a whole number of lots")

    target_slot = _slot_for_instrument(request.instrument_identifier)
    open_position = db.scalar(
        select(PaperPositionRecord)
        .where(
            PaperPositionRecord.status == "OPEN",
            PaperPositionRecord.slot_id == target_slot,
        )
        .with_for_update()
    )
    if request.side == "BUY":
        risk_settings = read_risk_settings(db)
        if risk_settings.emergency_stop:
            return _reject_order(db, order, "emergency stop is active")
        if open_position is not None:
            return _reject_order(db, order, "maximum simultaneous open positions reached")
        pending_buy_rows = list(db.scalars(select(PaperOrderRecord).where(
            PaperOrderRecord.side == "BUY",
            PaperOrderRecord.status.in_(PENDING_STATUSES),
            PaperOrderRecord.order_id != order.order_id,
        )))
        if any(_slot_for_instrument(row.instrument_identifier) == target_slot for row in pending_buy_rows):
            return _reject_order(db, order, "another BUY order is pending")
        daily_net_pnl = _daily_net_pnl(db)
        if daily_loss_limit_hit(daily_net_pnl, risk_settings):
            return _reject_order(db, order, "daily maximum loss reached")
        from app.portfolio.service import portfolio_summary
        avail_capital = portfolio_summary(db).available_capital
        required_funds = (request.reference_price * Decimal(request.quantity)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if avail_capital is not None and required_funds > avail_capital:
            return _reject_order(
                db,
                order,
                f"Insufficient available capital: Required ₹{required_funds} exceeds available ₹{avail_capital}",
            )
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
    from app.portfolio.service import daily_pnl_reset_at

    reset_at = daily_pnl_reset_at(db)
    if reset_at is not None and reset_at > start:
        start = reset_at  # "Reset Daily P&L" (paper): count only trades closed after the reset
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
    from app.portfolio.service import _account_record
    estimated_cost = estimate_fill_cost(db, order, fill.quantity, fill.price)
    account = _account_record(db)
    flat_brokerage = Decimal("0") if order.filled_quantity > 0 else (
        account.brokerage_per_order if account and account.brokerage_per_order is not None else Decimal("20.00")
    )
    custom_pct = account.transaction_cost_pct if account else None
    charges_breakdown = calculate_fno_charges(
        order.side,
        fill.quantity,
        fill.price,
        brokerage_flat=flat_brokerage,
        custom_cost_pct=custom_pct,
    )
    trade.brokerage = (trade.brokerage or Decimal("0")) + charges_breakdown.brokerage
    trade.stt = (trade.stt or Decimal("0")) + charges_breakdown.stt
    trade.exchange_txn_charges = (trade.exchange_txn_charges or Decimal("0")) + charges_breakdown.exchange_txn
    trade.gst = (trade.gst or Decimal("0")) + charges_breakdown.gst
    trade.stamp_duty = (trade.stamp_duty or Decimal("0")) + charges_breakdown.stamp_duty
    trade.sebi_charges = (trade.sebi_charges or Decimal("0")) + charges_breakdown.sebi_charges
    trade.transaction_costs += estimated_cost
    trade.net_realized_pnl = trade.gross_realized_pnl - trade.transaction_costs
    if order.exit_reason and not trade.exit_reason:
        trade.exit_reason = order.exit_reason

    order.charges = (order.charges + estimated_cost).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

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
    target_slot = _slot_for_instrument(order.instrument_identifier)
    position = db.scalar(
        select(PaperPositionRecord)
        .where(
            PaperPositionRecord.status == "OPEN",
            PaperPositionRecord.slot_id == target_slot,
        )
        .with_for_update()
    )
    if position is not None and position.opening_order_id != order.order_id:
        raise PaperExecutionError("another position is already open")

    if position is None:
        risk_cfg = read_risk_settings(db)
        brackets = calculate_fill_brackets(fill.price, risk_cfg.stop_loss_pct, risk_cfg.profit_target_pct)
        position = PaperPositionRecord(
            slot_id=target_slot,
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
            brokerage=Decimal("0"),
            stt=Decimal("0"),
            exchange_txn_charges=Decimal("0"),
            gst=Decimal("0"),
            stamp_duty=Decimal("0"),
            sebi_charges=Decimal("0"),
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
    risk_cfg = read_risk_settings(db)
    brackets = calculate_fill_brackets(average_entry, risk_cfg.stop_loss_pct, risk_cfg.profit_target_pct)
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
        .where(
            PaperPositionRecord.status == "OPEN",
            PaperPositionRecord.instrument_identifier == order.instrument_identifier,
        )
        .with_for_update()
    )
    if position is None:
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

    # Avoid reusing a previously cancelled/rejected client_order_id
    prior_attempts = db.scalar(select(func.count(PaperOrderRecord.order_id)).where(
        PaperOrderRecord.client_order_id.like(f"AUTO-EXIT-{position.id}-{reason}%")
    )) or 0
    suffix = f"-{prior_attempts + 1}" if prior_attempts > 0 else ""
    client_order_id = f"AUTO-EXIT-{position.id}-{reason}{suffix}"
    request = PaperOrderRequest(
        client_order_id=client_order_id,
        instrument_identifier=instrument_identifier,
        side="SELL",
        quantity=position.quantity,
        reference_price=mark_price,
        exit_reason=reason,
    )
    order = place_paper_order(db, request)
    return PositionMonitorResult(
        instrument_identifier=instrument_identifier,
        exit_reason=reason,
        pending_exit_order=order,
        status="exit_pending",
    )


def exit_paper_position(
    db: Session,
    exit_reason: str = "MANUAL_EXIT",
    custom_exit_price: Decimal | None = None,
    instrument_identifier: str | None = None,
) -> PaperOrderRecord:
    """
    Immediately close the active paper position (matching instrument_identifier if provided)
    with a simulated paper SELL market order.
    Strictly isolated: NEVER calls real broker endpoints.
    """
    stmt = select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN")
    if instrument_identifier:
        stmt = stmt.where(PaperPositionRecord.instrument_identifier == instrument_identifier)
    position = db.scalar(stmt.order_by(PaperPositionRecord.opened_at.desc()).limit(1).with_for_update())
    if position is None:
        raise PaperExecutionError("No active paper position to close")

    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    exit_price = custom_exit_price
    if exit_price is None:
        try:
            from app.strategy.three_candle_engine import three_candle_engine
            from app.strategy.user_strategy_registry import get_user_dual_strategy_engines, get_user_strategy_engine

            if user_id:
                dual = get_user_dual_strategy_engines(user_id, db=db)
                side = "PE" if position.instrument_identifier.upper().endswith("PE") else "CE"
                side_engine = dual.get(side)
                if side_engine and side_engine.setup.option_live_premium and side_engine.setup.option_live_premium > 0:
                    exit_price = Decimal(str(side_engine.setup.option_live_premium))
                if exit_price is None:
                    user_engine = get_user_strategy_engine(user_id, db=db)
                    if user_engine.setup.option_live_premium and user_engine.setup.option_live_premium > 0:
                        exit_price = Decimal(str(user_engine.setup.option_live_premium))
            elif three_candle_engine.setup.option_live_premium and three_candle_engine.setup.option_live_premium > 0:
                exit_price = Decimal(str(three_candle_engine.setup.option_live_premium))
        except Exception:
            pass

    if exit_price is None:
        mark = db.scalar(
            select(CandleRecord)
            .where(
                CandleRecord.instrument_id == position.instrument_identifier,
                CandleRecord.timeframe_minutes == 1,
            )
            .order_by(CandleRecord.timestamp.desc())
            .limit(1)
        )
        if mark:
            exit_price = Decimal(mark.close)
        else:
            exit_price = position.average_entry_price

    client_order_id = f"MANUAL-EXIT-{position.id}-{int(datetime.now().timestamp())}-{uuid4().hex[:4]}"
    order_req = PaperOrderRequest(
        client_order_id=client_order_id,
        instrument_identifier=position.instrument_identifier,
        side="SELL",
        quantity=position.quantity,
        reference_price=exit_price,
        order_type="MARKET",
        exit_reason=exit_reason,
    )
    sell_order = place_paper_order(db, order_req)
    if sell_order.status in PENDING_STATUSES:
        fill_req = PaperFillRequest(
            client_fill_id=f"FILL-{sell_order.order_id}",
            quantity=position.quantity,
            price=exit_price,
        )
        sell_order = apply_paper_fill(db, sell_order.order_id, fill_req)

    if sell_order.status == "REJECTED":
        raise PaperExecutionError(sell_order.rejection_reason or "Exit SELL order was rejected")

    try:
        from app.strategy.three_candle_engine import three_candle_engine
        from app.strategy.user_strategy_registry import get_user_dual_strategy_engines, get_user_strategy_engine
        from app.strategy.three_candle_service import persist_strategy_setup

        if user_id:
            dual = get_user_dual_strategy_engines(user_id, db=db)
            side = "PE" if position.instrument_identifier.upper().endswith("PE") else "CE"
            side_engine = dual.get(side)
            if side_engine and side_engine.setup.has_active_position:
                side_engine.record_exit_order_submitted(sell_order.order_id)
                side_engine.record_exit_fill(exit_price)
                persist_strategy_setup(db, side_engine.setup)

            user_engine = get_user_strategy_engine(user_id, db=db)
            if user_engine.setup.has_active_position and (
                not user_engine.setup.selected_contract_id
                or user_engine.setup.selected_contract_id == position.instrument_identifier
            ):
                user_engine.record_exit_order_submitted(sell_order.order_id)
                user_engine.record_exit_fill(exit_price)
                persist_strategy_setup(db, user_engine.setup)
        elif three_candle_engine.setup.has_active_position:
            three_candle_engine.record_exit_order_submitted(sell_order.order_id)
            three_candle_engine.record_exit_fill(exit_price)
            persist_strategy_setup(db, three_candle_engine.setup)
    except Exception:
        pass

    return sell_order
