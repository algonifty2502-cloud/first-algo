from datetime import time
from decimal import Decimal

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RiskSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    capital_allocation_pct: Decimal | None = Field(default=None, gt=0, le=100, max_digits=5, decimal_places=2)
    daily_max_loss: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)
    square_off_time: time = time(15, 15)
    emergency_stop: bool = False
    stop_loss_pct: Literal[10] = 10
    profit_target_pct: Literal[20] = 20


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


class EmergencyStopUpdate(BaseModel):
    active: bool
