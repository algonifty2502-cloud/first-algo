from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.models import SystemLogRecord


def record_event(
    db: Session,
    *,
    category: str,
    event: str,
    message: str,
    severity: str = "INFO",
    instrument_identifier: str | None = None,
    details: dict[str, Any] | None = None,
) -> SystemLogRecord:
    """Add an audit row to the current transaction; callers own the commit."""
    row = SystemLogRecord(
        category=category,
        severity=severity,
        event=event,
        message=message[:300],  # column width: a long broker text must never make the save fail
        instrument_identifier=instrument_identifier,
        details=details,
    )
    db.add(row)
    return row


def read_events(db: Session, limit: int = 200, category: str | None = None) -> list[SystemLogRecord]:
    statement = select(SystemLogRecord)
    if category:
        statement = statement.where(SystemLogRecord.category == category)
    statement = statement.order_by(SystemLogRecord.created_at.desc(), SystemLogRecord.id.desc()).limit(limit)
    return list(db.scalars(statement))
