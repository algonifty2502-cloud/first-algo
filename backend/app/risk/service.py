from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.service import record_event
from app.risk.models import RiskSettingsRecord
from app.risk.schemas import RiskSettings, RiskSettingsUpdate


def read_risk_settings(db: Session) -> RiskSettings:
    user_id = db.info.get("user_id")
    record = db.scalar(select(RiskSettingsRecord).where(
        RiskSettingsRecord.user_id == user_id if user_id else RiskSettingsRecord.user_id.is_(None)
    ))
    if record is None:
        return RiskSettings()
    return RiskSettings(
        capital_allocation_pct=record.capital_allocation_pct,
        daily_max_loss=record.daily_max_loss,
        square_off_time=record.square_off_time,
        emergency_stop=record.emergency_stop,
        stop_loss_pct=record.stop_loss_pct or Decimal("10"),
        profit_target_pct=record.profit_target_pct or Decimal("20"),
    )


def update_risk_settings(db: Session, settings: RiskSettingsUpdate) -> RiskSettings:
    user_id = db.info.get("user_id")
    record = db.scalar(select(RiskSettingsRecord).where(
        RiskSettingsRecord.user_id == user_id if user_id else RiskSettingsRecord.user_id.is_(None)
    ))
    if record is None:
        record = RiskSettingsRecord()
        db.add(record)
    record.capital_allocation_pct = settings.capital_allocation_pct
    record.daily_max_loss = settings.daily_max_loss
    record.square_off_time = settings.square_off_time
    if settings.stop_loss_pct is not None:
        record.stop_loss_pct = settings.stop_loss_pct
    if settings.profit_target_pct is not None:
        record.profit_target_pct = settings.profit_target_pct
    record_event(db, category="risk", event="risk_settings_updated",
                 message="Risk settings updated",
                 details={"capital_allocation_pct": str(settings.capital_allocation_pct) if settings.capital_allocation_pct is not None else None,
                          "daily_max_loss": str(settings.daily_max_loss) if settings.daily_max_loss is not None else None,
                          "square_off_time": settings.square_off_time.isoformat(),
                          "stop_loss_pct": str(settings.stop_loss_pct) if settings.stop_loss_pct is not None else None,
                          "profit_target_pct": str(settings.profit_target_pct) if settings.profit_target_pct is not None else None})
    db.commit()
    db.refresh(record)
    return read_risk_settings(db)


def set_emergency_stop(db: Session, active: bool) -> RiskSettings:
    user_id = db.info.get("user_id")
    record = db.scalar(select(RiskSettingsRecord).where(
        RiskSettingsRecord.user_id == user_id if user_id else RiskSettingsRecord.user_id.is_(None)
    ))
    if record is None:
        record = RiskSettingsRecord(emergency_stop=active)
        db.add(record)
    else:
        record.emergency_stop = active
    record_event(db, category="risk", event="emergency_stop_changed",
                 severity="WARNING" if active else "INFO",
                 message="Emergency stop activated" if active else "Emergency stop reset",
                 details={"active": active})
    db.commit()
    return read_risk_settings(db)
