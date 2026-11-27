from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Index, JSON, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, TenantScopedMixin


class SystemLogRecord(TenantScopedMixin, Base):
    # Keep separate from any legacy/runtime logger tables that may already exist.
    __tablename__ = "audit_events"
    __table_args__ = (
        CheckConstraint("severity IN ('INFO', 'WARNING', 'ERROR')", name="ck_system_log_severity"),
        Index("ix_audit_events_created", "created_at"),
        Index("ix_audit_events_category_created", "category", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[str] = mapped_column(String(40), nullable=False)
    severity: Mapped[str] = mapped_column(String(12), nullable=False, default="INFO")
    event: Mapped[str] = mapped_column(String(80), nullable=False)
    message: Mapped[str] = mapped_column(String(300), nullable=False)
    instrument_identifier: Mapped[str | None] = mapped_column(String(120), nullable=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
