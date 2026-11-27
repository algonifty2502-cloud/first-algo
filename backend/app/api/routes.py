from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import get_db

router = APIRouter(prefix="/api/v1")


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
