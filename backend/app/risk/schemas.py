from datetime import time
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _strip_time_tz(value: time) -> time:
    return value.replace(tzinfo=None) if value.tzinfo is not None else value


class RiskSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    capital_allocation_pct: Decimal | None = Field(default=None, gt=0, le=100, max_digits=5, decimal_places=2)
    daily_max_loss: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)
    square_off_time: time = time(15, 15)
    emergency_stop: bool = False
    stop_loss_pct: Decimal = Field(default=Decimal("10"), gt=0, le=100, max_digits=5, decimal_places=2)
    profit_target_pct: Decimal = Field(default=Decimal("20"), gt=0, le=500, max_digits=5, decimal_places=2)

    @field_validator("square_off_time")
    @classmethod
    def normalize_square_off_time(cls, value: time) -> time:
        return _strip_time_tz(value)


class FillBrackets(BaseModel):
    average_fill_price: Decimal
    stop_loss_price: Decimal
    target_price: Decimal


class PositionSizingResult(BaseModel):
    lot_size: int
    lots: int
    quantity: int
    estimated_premium: Decimal
    premium_required: Decimal
    margin_required: Decimal
    allocation_limit: Decimal


class RiskSettingsUpdate(BaseModel):
    capital_allocation_pct: Decimal | None = Field(default=None, gt=0, le=100, max_digits=5, decimal_places=2)
    daily_max_loss: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)
    square_off_time: time = time(15, 15)
    stop_loss_pct: Decimal | None = Field(default=None, gt=0, le=100, max_digits=5, decimal_places=2)
    profit_target_pct: Decimal | None = Field(default=None, gt=0, le=500, max_digits=5, decimal_places=2)

    @field_validator("square_off_time")
    @classmethod
    def normalize_square_off_time(cls, value: time) -> time:
        return _strip_time_tz(value)


class EmergencyStopUpdate(BaseModel):
    active: bool


class EmergencyStopResult(RiskSettings):
    """Risk settings plus the square-off report produced when the emergency stop is activated."""

    square_off: dict[str, Any] | None = None
