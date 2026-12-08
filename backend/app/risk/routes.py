from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db import get_db
from app.risk.schemas import EmergencyStopResult, EmergencyStopUpdate, RiskSettings, RiskSettingsUpdate
from app.risk.square_off import EMERGENCY_STOP, square_off_all_and_stop_algo
from app.risk.service import read_risk_settings, set_emergency_stop, update_risk_settings

router = APIRouter(prefix="/api/v1/risk", tags=["risk"])


@router.get("/settings", response_model=RiskSettings)
def get_settings(db: Session = Depends(get_db)) -> RiskSettings:
    return read_risk_settings(db)


@router.put("/settings", response_model=RiskSettings)
def put_settings(settings: RiskSettingsUpdate, db: Session = Depends(get_db)) -> RiskSettings:
    return update_risk_settings(db, settings)


@router.put("/emergency-stop", response_model=EmergencyStopResult)
def put_emergency_stop(update: EmergencyStopUpdate, db: Session = Depends(get_db)) -> EmergencyStopResult:
    """
    Activating the emergency stop immediately (in this request):
      - stops the algo (CE, PE and legacy engines), even when no position is open,
      - cancels pending paper orders,
      - squares off every open position at that strike's live market rate.
    Resetting only clears the flag; the algo must be started again manually.
    """
    settings = set_emergency_stop(db, update.active)
    report = None
    if update.active:
        report = square_off_all_and_stop_algo(db, db.info.get("user_id"), EMERGENCY_STOP).to_dict()
        settings = read_risk_settings(db)
    return EmergencyStopResult(**settings.model_dump(), square_off=report)
