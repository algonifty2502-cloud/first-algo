from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db import get_db
from app.portfolio.schemas import PortfolioAccount, PortfolioAccountUpdate, PortfolioSummary, ResetCapitalRequest, ResetDailyPnlRequest
from app.portfolio.service import (
    get_portfolio_account,
    pnl_history,
    portfolio_summary,
    reset_daily_pnl,
    reset_virtual_capital,
    update_portfolio_account,
)

router = APIRouter(prefix="/api/v1/portfolio", tags=["portfolio"])


@router.get("/account", response_model=PortfolioAccount)
def account(db: Session = Depends(get_db)) -> PortfolioAccount:
    return get_portfolio_account(db)


@router.put("/account", response_model=PortfolioAccount)
def update_account(
    settings: PortfolioAccountUpdate,
    db: Session = Depends(get_db),
) -> PortfolioAccount:
    return update_portfolio_account(db, settings)


@router.get("/summary", response_model=PortfolioSummary)
def summary(db: Session = Depends(get_db)) -> PortfolioSummary:
    return portfolio_summary(db)


@router.get("/pnl-history")
def paper_pnl_history(db: Session = Depends(get_db)) -> dict:
    """All stored paper P&L: closed trades grouped by trading day, newest first."""
    return pnl_history(db)


@router.post("/reset-virtual-capital", response_model=PortfolioSummary)
def reset_capital(
    request: ResetCapitalRequest,
    db: Session = Depends(get_db),
) -> PortfolioSummary:
    if not request.confirm:
        raise HTTPException(status_code=400, detail="Virtual capital reset requires explicit user confirmation.")
    return reset_virtual_capital(db, starting_capital=request.starting_capital)


@router.post("/reset-daily-pnl", response_model=PortfolioSummary)
def reset_paper_daily_pnl(
    request: ResetDailyPnlRequest,
    db: Session = Depends(get_db),
) -> PortfolioSummary:
    """PAPER mode only: today's Daily P&L back to 0.00 (no trades or capital are changed)."""
    if not request.confirm:
        raise HTTPException(status_code=400, detail="Daily P&L reset requires explicit user confirmation.")
    from app.broker.registry import get_user_broker_registry

    if get_user_broker_registry(db.info.get("user_id"), db=db).is_live_trading_enabled():
        raise HTTPException(status_code=409, detail="Daily P&L reset is available in PAPER mode only.")
    return reset_daily_pnl(db)
