from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db import get_db
from app.portfolio.schemas import PortfolioAccount, PortfolioAccountUpdate, PortfolioSummary, ResetCapitalRequest
from app.portfolio.service import (
    get_portfolio_account,
    portfolio_summary,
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


@router.post("/reset-virtual-capital", response_model=PortfolioSummary)
def reset_capital(
    request: ResetCapitalRequest,
    db: Session = Depends(get_db),
) -> PortfolioSummary:
    if not request.confirm:
        raise HTTPException(status_code=400, detail="Virtual capital reset requires explicit user confirmation.")
    return reset_virtual_capital(db, starting_capital=request.starting_capital)
