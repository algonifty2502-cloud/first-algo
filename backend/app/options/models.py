from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, TenantScopedMixin


class OptionContractRecord(Base):
    __tablename__ = "option_contracts"
    __table_args__ = (
        CheckConstraint("underlying = 'NIFTY'", name="ck_option_underlying_nifty"),
        CheckConstraint("segment = 'OPTIONS'", name="ck_option_segment_options"),
        CheckConstraint("option_type IN ('CE', 'PE')", name="ck_option_type_valid"),
        CheckConstraint("strike_price > 0", name="ck_option_strike_positive"),
        Index("ix_option_contracts_expiry_strike", "expiry", "strike_price"),
    )

    instrument_identifier: Mapped[str] = mapped_column(String(120), primary_key=True)
    underlying: Mapped[str] = mapped_column(String(16), nullable=False)
    segment: Mapped[str] = mapped_column(String(16), nullable=False)
    option_type: Mapped[str] = mapped_column(String(4), nullable=False)
    strike_price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    expiry: Mapped[date] = mapped_column(Date, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="simulated")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class OptionMasterSnapshotRecord(TenantScopedMixin, Base):
    __tablename__ = "option_master_snapshots"
    __table_args__ = (
        CheckConstraint("reference_spot > 0", name="ck_option_snapshot_spot_positive"),
        CheckConstraint("strike_step > 0", name="ck_option_snapshot_step_positive"),
        CheckConstraint("lot_size > 0", name="ck_option_snapshot_lot_size_positive"),
        Index("ix_option_master_snapshots_expiry_created", "expiry", "created_at"),
        UniqueConstraint("user_id", "snapshot_id", name="uq_option_snapshot_owner"),
    )

    snapshot_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    reference_spot: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    strike_step: Mapped[Decimal] = mapped_column(Numeric(8, 2), nullable=False)
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False)
    expiry: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class OptionMasterEntryRecord(TenantScopedMixin, Base):
    __tablename__ = "option_master_entries"
    __table_args__ = (
        UniqueConstraint("user_id", "snapshot_id", "instrument_identifier", name="uq_option_entry_owner"),
        ForeignKeyConstraint(["snapshot_id"], ["option_master_snapshots.snapshot_id"], ondelete="CASCADE"),
        ForeignKeyConstraint(["user_id", "snapshot_id"], ["option_master_snapshots.user_id", "option_master_snapshots.snapshot_id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["instrument_identifier"], ["option_contracts.instrument_identifier"], ondelete="CASCADE"
        ),
    )

    snapshot_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    instrument_identifier: Mapped[str] = mapped_column(String(120), primary_key=True)
    is_atm: Mapped[bool] = mapped_column(Boolean, nullable=False)


class SelectedInstrumentRecord(TenantScopedMixin, Base):
    __tablename__ = "selected_instruments"
    __table_args__ = (
        UniqueConstraint("user_id", "session_date", name="uq_selected_instrument_user_session"),
        ForeignKeyConstraint(
            ["user_id", "snapshot_id", "instrument_identifier"],
            ["option_master_entries.user_id", "option_master_entries.snapshot_id", "option_master_entries.instrument_identifier"],
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_date: Mapped[date] = mapped_column(Date, nullable=False)
    snapshot_id: Mapped[str] = mapped_column(String(32), nullable=False)
    instrument_identifier: Mapped[str] = mapped_column(String(120), nullable=False)
    algo_locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    selected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    unlocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
