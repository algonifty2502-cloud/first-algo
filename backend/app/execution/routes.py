from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.execution.models import PaperOrderRecord, PaperPositionRecord, PaperTradeRecord
from app.execution.schemas import (
    PaperFillRequest,
    PaperOrder,
    PaperOrderRejectRequest,
    PaperOrderRequest,
    PaperPosition,
    PaperTrade,
    PositionMonitorRequest,
    PositionMonitorResult,
)
from app.execution.service import (
    PaperExecutionError,
    apply_paper_fill,
    cancel_paper_order,
    exit_paper_position,
    monitor_position,
    place_paper_order,
    reject_paper_order,
)

router = APIRouter(prefix="/api/v1/paper", tags=["paper-execution"])
MARKET_TZ = ZoneInfo("Asia/Kolkata")


def _execution_http_error(exc: PaperExecutionError) -> HTTPException:
    status_code = 404 if "not found" in str(exc) else 409
    return HTTPException(status_code=status_code, detail=str(exc))


def _ist_day_bounds_utc(target_date: date, db: Session) -> tuple[datetime, datetime]:
    start_ist = datetime.combine(target_date, time.min, tzinfo=MARKET_TZ)
    end_ist = start_ist + timedelta(days=1)
    start_utc = start_ist.astimezone(timezone.utc)
    end_utc = end_ist.astimezone(timezone.utc)
    if db.bind is not None and db.bind.dialect.name == "sqlite":
        start_utc = start_utc.replace(tzinfo=None)
        end_utc = end_utc.replace(tzinfo=None)
    return start_utc, end_utc


@router.post("/orders", response_model=PaperOrder)
def create_order(request: PaperOrderRequest, db: Session = Depends(get_db)) -> PaperOrderRecord:
    return place_paper_order(db, request)


@router.get("/orders", response_model=list[PaperOrder])
def list_orders(
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    order_date: Annotated[date | None, Query(description="Filter orders by IST calendar date (YYYY-MM-DD)")] = None,
    db: Session = Depends(get_db),
) -> list[PaperOrderRecord]:
    stmt = select(PaperOrderRecord)
    if order_date is not None:
        start_utc, end_utc = _ist_day_bounds_utc(order_date, db)
        stmt = stmt.where(
            PaperOrderRecord.created_at >= start_utc,
            PaperOrderRecord.created_at < end_utc,
        )
    stmt = stmt.order_by(PaperOrderRecord.created_at.desc()).limit(limit)
    return list(db.scalars(stmt))


@router.get("/orders/{order_id}", response_model=PaperOrder)
def get_order(order_id: str, db: Session = Depends(get_db)) -> PaperOrderRecord:
    order = db.get(PaperOrderRecord, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="paper order not found")
    return order


@router.post("/orders/{order_id}/fills", response_model=PaperOrder)
def record_fill(
    order_id: str,
    request: PaperFillRequest,
    db: Session = Depends(get_db),
) -> PaperOrderRecord:
    try:
        return apply_paper_fill(db, order_id, request)
    except PaperExecutionError as exc:
        raise _execution_http_error(exc) from exc


@router.post("/orders/{order_id}/cancel", response_model=PaperOrder)
def cancel_order(order_id: str, db: Session = Depends(get_db)) -> PaperOrderRecord:
    try:
        return cancel_paper_order(db, order_id)
    except PaperExecutionError as exc:
        raise _execution_http_error(exc) from exc


@router.post("/orders/{order_id}/reject", response_model=PaperOrder)
def reject_order(
    order_id: str,
    request: PaperOrderRejectRequest,
    db: Session = Depends(get_db),
) -> PaperOrderRecord:
    try:
        return reject_paper_order(db, order_id, request.reason)
    except PaperExecutionError as exc:
        raise _execution_http_error(exc) from exc


@router.get("/positions/current", response_model=PaperPosition)
def current_position(db: Session = Depends(get_db)) -> PaperPositionRecord:
    position = db.scalar(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN"))
    if position is None:
        raise HTTPException(status_code=404, detail="no open paper position")
    return position


@router.post("/positions/exit", response_model=PaperOrder)
def exit_active_position(
    exit_reason: str = "MANUAL_EXIT",
    instrument_identifier: str | None = None,
    db: Session = Depends(get_db),
) -> PaperOrderRecord:
    try:
        return exit_paper_position(db, exit_reason=exit_reason, instrument_identifier=instrument_identifier)
    except PaperExecutionError as exc:
        raise _execution_http_error(exc) from exc


@router.post("/positions/{instrument_identifier}/monitor", response_model=PositionMonitorResult)
def monitor_current_position(
    instrument_identifier: str,
    request: PositionMonitorRequest,
    db: Session = Depends(get_db),
) -> PositionMonitorResult:
    try:
        return monitor_position(db, instrument_identifier, request.mark_price)
    except PaperExecutionError as exc:
        raise _execution_http_error(exc) from exc


@router.get("/trades", response_model=list[PaperTrade])
def list_trades(
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    trade_date: Annotated[date | None, Query(description="Filter trades/margin records by IST calendar date (YYYY-MM-DD)")] = None,
    db: Session = Depends(get_db),
) -> list[PaperTradeRecord]:
    stmt = select(PaperTradeRecord)
    if trade_date is not None:
        start_utc, end_utc = _ist_day_bounds_utc(trade_date, db)
        stmt = stmt.where(
            or_(
                and_(PaperTradeRecord.opened_at >= start_utc, PaperTradeRecord.opened_at < end_utc),
                and_(PaperTradeRecord.closed_at >= start_utc, PaperTradeRecord.closed_at < end_utc),
            )
        )
    stmt = stmt.order_by(PaperTradeRecord.opened_at.desc()).limit(limit)
    return list(db.scalars(stmt))
