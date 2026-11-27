from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db import get_db
from app.portfolio.schemas import PortfolioAccount, PortfolioAccountUpdate, PortfolioSummary
from app.portfolio.service import get_portfolio_account, portfolio_summary, update_portfolio_account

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
