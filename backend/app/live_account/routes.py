"""LIVE mode endpoints: real broker account data (never the paper ledger)."""
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.db import get_db
from app.live_account.service import LiveAccountError, close_algo_position, live_orders, live_pnl_history, live_portfolio_summary, live_trades

router = APIRouter(prefix="/api/v1/live", tags=["live-account"])


def _uid(db: Session) -> Optional[str]:
    return db.info.get("user_id") if hasattr(db, "info") else None


def _http(exc: LiveAccountError) -> HTTPException:
    return HTTPException(status_code=409, detail=str(exc))


@router.get("/portfolio/summary")
def live_summary(db: Session = Depends(get_db)) -> dict[str, Any]:
    try:
        return live_portfolio_summary(_uid(db), db)
    except LiveAccountError as exc:
        raise _http(exc)


@router.get("/pnl-history")
def live_pnl(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Closed LIVE trades grouped by trading day (never the paper ledger)."""
    return live_pnl_history(_uid(db), db)


@router.post("/positions/exit")
def exit_live_position(
    instrument_identifier: Annotated[str, Query(min_length=1, max_length=100)],
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Square off one open algo position with a real MARKET SELL."""
    try:
        return close_algo_position(_uid(db), instrument_identifier, db)
    except LiveAccountError as exc:
        raise _http(exc)


@router.get("/orders")
def list_live_orders(
    order_date: Annotated[Optional[str], Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    try:
        return live_orders(_uid(db), db, order_date=order_date, limit=limit)
    except LiveAccountError as exc:
        raise _http(exc)


@router.get("/trades")
def list_live_trades(
    trade_date: Annotated[Optional[str], Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    try:
        return live_trades(_uid(db), db, trade_date=trade_date, limit=limit)
    except LiveAccountError as exc:
        raise _http(exc)
