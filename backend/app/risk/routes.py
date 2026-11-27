from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db import get_db
from app.risk.schemas import EmergencyStopUpdate, RiskSettings, RiskSettingsUpdate
from app.risk.service import read_risk_settings, set_emergency_stop, update_risk_settings

router = APIRouter(prefix="/api/v1/risk", tags=["risk"])


@router.get("/settings", response_model=RiskSettings)
def get_settings(db: Session = Depends(get_db)) -> RiskSettings:
    return read_risk_settings(db)


@router.put("/settings", response_model=RiskSettings)
def put_settings(settings: RiskSettingsUpdate, db: Session = Depends(get_db)) -> RiskSettings:
    return update_risk_settings(db, settings)


@router.put("/emergency-stop", response_model=RiskSettings)
def put_emergency_stop(update: EmergencyStopUpdate, db: Session = Depends(get_db)) -> RiskSettings:
    return set_emergency_stop(db, update.active)
