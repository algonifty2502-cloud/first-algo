from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class SimulatedMasterRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    reference_spot: Decimal = Field(gt=0, max_digits=14, decimal_places=4)
    strike_step: Decimal = Field(gt=0, max_digits=8, decimal_places=2)
    lot_size: int = Field(gt=0, le=100000)
    expiry: date
    option_type: Literal["CE", "PE"] = "CE"


class OptionContract(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    snapshot_id: str
    instrument_identifier: str
    underlying: Literal["NIFTY"]
    segment: Literal["OPTIONS"]
    option_type: Literal["CE", "PE"]
    strike_price: Decimal
    expiry: date
    lot_size: int
    reference_spot: Decimal
    is_atm: bool
    source: str = "simulated"


class ContractSelectionRequest(BaseModel):
    snapshot_id: str = Field(min_length=32, max_length=32)
    instrument_identifier: str = Field(min_length=1, max_length=120)


class ContractSession(BaseModel):
    session_date: date
    snapshot_id: str
    contract: OptionContract
    algo_locked: bool
    selected_at: datetime
    locked_at: datetime | None


class SimulatedMasterResult(BaseModel):
    source: Literal["simulated"] = "simulated"
    snapshot_id: str
    contracts: list[OptionContract]
    selected_instrument_identifier: None = None


class ExpiryOption(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    date: date
    display: str
    label: str
    type: Literal["WEEKLY", "MONTHLY"]
    days_to_expiry: int
    is_current: bool
    underlying: str = "NIFTY"
