from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.auth.routes import require_authenticated_user
from app.broker.registry import multi_broker_registry
from app.db import get_db
from app.readiness.models import ContinuousMonitorStatus, ReadinessReport
from app.readiness.service import live_readiness_service

router = APIRouter(prefix="/api/v1/readiness", tags=["readiness"])


@router.get("/report", response_model=ReadinessReport)
def get_readiness_report(
    db: Session = Depends(get_db),
    user: Any = Depends(require_authenticated_user),
) -> ReadinessReport:
    """Retrieve full readiness report across all 20 critical safety checks."""
    user_id = str(user.id) if hasattr(user, "id") else None
    return live_readiness_service.evaluate_readiness(db, user_id=user_id)


@router.post("/verify", response_model=ReadinessReport)
def run_readiness_verification(
    db: Session = Depends(get_db),
    user: Any = Depends(require_authenticated_user),
) -> ReadinessReport:
    """Run an active, fresh verification assessment of all 20 readiness checks."""
    user_id = str(user.id) if hasattr(user, "id") else None
    return live_readiness_service.evaluate_readiness(db, user_id=user_id)


@router.get("/monitor", response_model=ContinuousMonitorStatus)
def continuous_readiness_monitor(
    db: Session = Depends(get_db),
    user: Any = Depends(require_authenticated_user),
) -> ContinuousMonitorStatus:
    """Continuous health monitoring status for database, market data, broker, and risk."""
    user_id = str(user.id) if hasattr(user, "id") else None
    return live_readiness_service.continuous_monitor(db, user_id=user_id)


@router.post("/live/enable")
def gate_and_enable_live_trading(
    request: Request,
    db: Session = Depends(get_db),
    user: Any = Depends(require_authenticated_user),
) -> dict[str, Any]:
    """
    STRICT READINESS GATE:
    Evaluates all 20 checks. If ANY critical check is FAIL, BLOCKED or NOT_TESTED,
    live mode activation is strictly rejected with HTTP 409 and detailed breakdown.
    """
    user_id = str(user.id) if hasattr(user, "id") else None
    report = live_readiness_service.evaluate_readiness(db, user_id=user_id)

    if not report.can_enable_live:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Live Trading is BLOCKED by the Readiness Gate. All 20 critical checks must pass before live trading can be activated.",
                "overall_status": report.overall_status.value,
                "blockers_count": report.blockers_count,
                "critical_failures": report.critical_failures,
            },
        )

    # If all 20 checks pass, enable live trading on registry
    return multi_broker_registry.enable_live_trading(confirmation=True)
