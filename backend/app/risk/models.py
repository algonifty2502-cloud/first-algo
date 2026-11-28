from datetime import datetime, time
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, DateTime, Integer, Numeric, Time, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, TenantScopedMixin


class RiskSettingsRecord(TenantScopedMixin, Base):
    __tablename__ = "risk_settings"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_risk_settings_user"),
        CheckConstraint("capital_allocation_pct IS NULL OR (capital_allocation_pct > 0 AND capital_allocation_pct <= 100)", name="ck_risk_allocation_range"),
        CheckConstraint("daily_max_loss IS NULL OR daily_max_loss > 0", name="ck_risk_daily_loss_positive"),
        CheckConstraint("stop_loss_pct > 0 AND stop_loss_pct <= 100", name="ck_risk_stop_loss_range"),
        CheckConstraint("profit_target_pct > 0 AND profit_target_pct <= 500", name="ck_risk_target_range"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    capital_allocation_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    daily_max_loss: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    square_off_time: Mapped[time] = mapped_column(Time, nullable=False, default=time(15, 15))
    emergency_stop: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    stop_loss_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=Decimal("10"))
    profit_target_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=Decimal("20"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
