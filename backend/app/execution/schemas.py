from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PaperOrderRequest(BaseModel):
    client_order_id: str = Field(min_length=1, max_length=120)
    instrument_identifier: str = Field(min_length=1, max_length=120)
    side: Literal["BUY", "SELL"]
    quantity: int = Field(gt=0)
    reference_price: Decimal = Field(gt=0, max_digits=14, decimal_places=4)
    order_type: str = "MARKET"
    trigger_price: Decimal | None = None
    strategy_id: str | None = "THREE_CANDLE"
    broker_reference: str | None = "PAPER_MODE"
    exit_reason: str | None = None


class PaperFillRequest(BaseModel):
    client_fill_id: str = Field(min_length=1, max_length=120)
    quantity: int = Field(gt=0)
    price: Decimal = Field(gt=0, max_digits=14, decimal_places=4)


class PaperOrder(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order_id: str
    client_order_id: str
    instrument_identifier: str
    side: Literal["BUY", "SELL"]
    requested_quantity: int
    filled_quantity: int
    average_fill_price: Decimal | None
    reference_price: Decimal
    status: Literal["PENDING", "PARTIALLY_FILLED", "FILLED", "CANCELLED", "REJECTED"]
    rejection_reason: str | None
    order_type: str = "MARKET"
    trigger_price: Decimal | None = None
    strategy_id: str | None = "THREE_CANDLE"
    broker_reference: str | None = "PAPER_MODE"
    charges: Decimal = Decimal("0")
    exit_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class PaperPosition(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    instrument_identifier: str
    quantity: int
    average_entry_price: Decimal
    stop_loss_price: Decimal
    target_price: Decimal
    status: Literal["OPEN", "CLOSED"]
    opened_at: datetime
    closed_at: datetime | None


class PaperTrade(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    instrument_identifier: str
    entry_quantity: int
    exit_quantity: int
    average_entry_price: Decimal
    average_exit_price: Decimal | None
    gross_realized_pnl: Decimal
    brokerage: Decimal = Decimal("0")
    stt: Decimal = Decimal("0")
    exchange_txn_charges: Decimal = Decimal("0")
    gst: Decimal = Decimal("0")
    stamp_duty: Decimal = Decimal("0")
    sebi_charges: Decimal = Decimal("0")
    transaction_costs: Decimal
    net_realized_pnl: Decimal
    exit_reason: str | None = None
    status: Literal["OPEN", "CLOSED"]
    opened_at: datetime
    closed_at: datetime | None


class PositionMonitorRequest(BaseModel):
    mark_price: Decimal = Field(gt=0, max_digits=14, decimal_places=4)


class PositionMonitorResult(BaseModel):
    instrument_identifier: str
    exit_reason: Literal["stop_loss", "profit_target", "emergency_stop", "intraday_square_off"] | None
    pending_exit_order: PaperOrder | None
    status: Literal["no_position", "watching", "exit_pending"]


class PaperOrderRejectRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=240)
