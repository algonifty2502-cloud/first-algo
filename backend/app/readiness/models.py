from datetime import datetime
from enum import Enum
from typing import Any
from pydantic import BaseModel, Field


class CheckStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    BLOCKED = "BLOCKED"
    NOT_TESTED = "NOT_TESTED"


class OverallStatus(str, Enum):
    READY = "READY"
    BLOCKED = "BLOCKED"
    FAILING = "FAILING"


class ReadinessCheckItem(BaseModel):
    code: str = Field(description="Unique check identifier, e.g. CHECK_01_DATABASE")
    title: str = Field(description="Human-readable title")
    category: str = Field(description="Verification category")
    status: CheckStatus
    is_critical: bool = True
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)
    blockers: list[str] = Field(default_factory=list)
    remediation: str = ""
    verified_at: datetime


class ReadinessSummary(BaseModel):
    total_checks: int
    passed: int
    blocked: int
    failed: int
    not_tested: int


class ReadinessReport(BaseModel):
    overall_status: OverallStatus
    can_enable_live: bool
    selected_broker: str
    execution_mode: str
    summary: ReadinessSummary
    blockers_count: int
    critical_failures: list[str]
    checks: list[ReadinessCheckItem]
    evaluated_at: datetime


class ContinuousMonitorStatus(BaseModel):
    healthy: bool
    market_data: dict[str, Any]
    database: dict[str, Any]
    broker: dict[str, Any]
    positions: dict[str, Any]
    risk: dict[str, Any]
    timestamp: datetime
