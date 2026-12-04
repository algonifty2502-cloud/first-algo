from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import get_db

router = APIRouter(prefix="/api/v1")
dashboard_router = APIRouter(prefix="/api/v1/dashboard", tags=["dashboard"])


@router.get("/")
def root() -> dict[str, str]:
    return {
        "service": "NIFTY LL-LH Trading System",
        "stage": "development",
        "execution_mode": "paper_only",
    }


@router.get("/health")
def health(db: Session = Depends(get_db)) -> dict[str, str]:
    db.execute(text("SELECT 1"))
    return {"status": "ok", "database": "connected"}


@dashboard_router.get("/snapshot")
def dashboard_snapshot(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Return initial dashboard state in one authenticated round-trip using a single DB session."""
    from app.broker.routes import get_multi_broker_summary
    from app.execution.routes import list_orders, list_trades
    from app.execution.schemas import PaperOrder, PaperTrade
    from app.market_data.routes import angel_one_feed_status, live_data_provider_status
    from app.options.routes import read_market_expiries
    from app.options.schemas import ContractSession
    from app.options.service import contract_to_schema, get_selected_contract
    from app.portfolio.service import get_portfolio_account, portfolio_summary
    from app.risk.service import read_risk_settings
    from app.strategy.routes import automation_status

    portfolio = portfolio_summary(db)
    account = get_portfolio_account(db)
    risk = read_risk_settings(db)
    sel_tuple = get_selected_contract(db)
    selected = None
    if sel_tuple is not None:
        sel_rec, entry_rec, contract_rec, snap_rec = sel_tuple
        selected = ContractSession(
            session_date=sel_rec.session_date,
            snapshot_id=sel_rec.snapshot_id,
            contract=contract_to_schema(entry_rec, contract_rec, snap_rec),
            algo_locked=sel_rec.algo_locked,
            selected_at=sel_rec.selected_at,
            locked_at=sel_rec.locked_at,
        ).model_dump(mode="json")

    orders = [PaperOrder.model_validate(o).model_dump(mode="json") for o in list_orders(limit=100, db=db)]
    trades = [PaperTrade.model_validate(t).model_dump(mode="json") for t in list_trades(limit=100, db=db)]
    provider = live_data_provider_status().model_dump(mode="json")
    automation = automation_status(db)
    brokers = get_multi_broker_summary(db)
    feed_status = angel_one_feed_status(db).model_dump(mode="json")
    expiries = read_market_expiries(count=10)

    return {
        "health": {"status": "ok", "database": "connected"},
        "portfolio": portfolio.model_dump(mode="json"),
        "account": account.model_dump(mode="json"),
        "risk": risk.model_dump(mode="json"),
        "selected": selected,
        "orders": orders,
        "trades": trades,
        "provider": provider,
        "automation": automation,
        "brokers": brokers,
        "feed_status": feed_status,
        "expiries": expiries,
    }
