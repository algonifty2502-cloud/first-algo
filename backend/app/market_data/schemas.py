from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Candle(BaseModel):
    model_config = ConfigDict(frozen=True)

    timestamp: datetime
    open: Decimal = Field(gt=0, max_digits=14, decimal_places=4)
    high: Decimal = Field(gt=0, max_digits=14, decimal_places=4)
    low: Decimal = Field(gt=0, max_digits=14, decimal_places=4)
    close: Decimal = Field(gt=0, max_digits=14, decimal_places=4)
    volume: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_ohlc(self) -> "Candle":
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("timestamp must include a timezone offset")
        if self.high < max(self.open, self.close, self.low):
            raise ValueError("high must be at least as large as open, low, and close")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("low must be no larger than open, high, and close")
        return self

    def as_utc(self) -> "Candle":
        return self.model_copy(update={"timestamp": self.timestamp.astimezone(timezone.utc)})


class CandleResponse(Candle):
    instrument_id: str
    timeframe_minutes: Literal[1, 5, 15]
    source: Literal["historical", "simulated", "mixed", "angel_one"]


class CandleBatchResult(BaseModel):
    instrument_id: str
    timeframe_minutes: Literal[1, 5, 15]
    received: int
    inserted: int
    duplicates: int
    missing_timestamps: list[datetime]
    missing_truncated: bool = False


class SimulatedCandleRequest(Candle):
    instrument_id: str = Field(min_length=1, max_length=100)


class SimulatedFeedStart(BaseModel):
    instrument_id: str = Field(min_length=1, max_length=100)
    initial_price: Decimal = Field(gt=0, max_digits=14, decimal_places=4)
    interval_seconds: int = Field(default=5, ge=1, le=60)


class SimulatedFeedStatus(BaseModel):
    instrument_id: str
    status: Literal["started", "already_running", "stopped", "not_running"]


class LiveDataProviderStatus(BaseModel):
    connected: bool
    provider: str | None
    status: Literal["connected", "disconnected"]
    message: str
