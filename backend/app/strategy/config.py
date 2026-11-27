from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SwingConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    left_bars: int = Field(default=2, ge=1, le=20)
    right_bars: int = Field(default=2, ge=1, le=20)


class ExecutionMappingConfig(BaseModel):
    """Legacy Phase 3 signal record mapping; Phase 9 uses its separately approved entry engine."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = False
    entry_condition: str | None = None
    execution_side: Literal["BUY_CE"] | None = None

    @model_validator(mode="after")
    def require_explicit_condition_when_enabled(self) -> "ExecutionMappingConfig":
        if self.enabled and (not self.entry_condition or self.execution_side is None):
            raise ValueError("enabled execution mapping requires a confirmed entry condition and BUY_CE side")
        return self
