from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class SystemLog(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    category: str
    severity: Literal["INFO", "WARNING", "ERROR"]
    event: str
    message: str
    instrument_identifier: str | None
    details: dict[str, Any] | None
    created_at: datetime
