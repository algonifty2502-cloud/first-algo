from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.execution.schemas import PaperPosition


class PortfolioAccountUpdate(BaseModel):
    total_capital: Decimal = Field(gt=0, max_digits=16, decimal_places=2)
    brokerage_per_order: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=4)
    transaction_cost_pct: Decimal | None = Field(default=None, ge=0, max_digits=6, decimal_places=4)


class ResetCapitalRequest(BaseModel):
    confirm: bool = Field(..., description="Must be true to confirm reset")
    starting_capital: Decimal = Field(default=Decimal("100000.00"), gt=0, max_digits=16, decimal_places=2)


class ResetDailyPnlRequest(BaseModel):
    confirm: bool = Field(..., description="Must be true to confirm the paper Daily P&L reset")


class PortfolioAccount(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    total_capital: Decimal | None
    brokerage_per_order: Decimal | None
    transaction_cost_pct: Decimal | None
    cost_estimate_configured: bool


class PortfolioSummary(BaseModel):
    total_capital: Decimal | None
    available_capital: Decimal | None
    used_capital: Decimal
    reserved_funds: Decimal = Decimal("0")
    current_equity: Decimal = Decimal("0")
    open_positions: list[PaperPosition]
    closed_positions: int
    realized_gross_pnl: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal | None
    daily_realized_pnl: Decimal
    daily_unrealized_pnl: Decimal | None
    daily_pnl: Decimal
    winning_trades: int
    losing_trades: int
    break_even_trades: int
    win_rate_pct: Decimal | None
    brokerage_and_cost_estimate: Decimal
    total_charges: Decimal = Decimal("0")
    cost_estimate_configured: bool
    latest_mark_price: Decimal | None
    latest_mark_at: datetime | None
