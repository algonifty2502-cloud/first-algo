from datetime import datetime
from decimal import Decimal
from typing import Optional
from uuid import uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, TenantScopedMixin


class PaperOrderRecord(TenantScopedMixin, Base):
    __tablename__ = "paper_orders"
    __table_args__ = (
        UniqueConstraint("user_id", "client_order_id", name="uq_paper_order_client_id"),
        CheckConstraint("side IN ('BUY', 'SELL')", name="ck_paper_order_side"),
        CheckConstraint("status IN ('PENDING', 'PARTIALLY_FILLED', 'FILLED', 'CANCELLED', 'REJECTED')", name="ck_paper_order_status"),
        CheckConstraint("requested_quantity > 0", name="ck_paper_order_quantity_positive"),
        CheckConstraint("filled_quantity >= 0 AND filled_quantity <= requested_quantity", name="ck_paper_order_filled_range"),
        Index("ix_paper_orders_instrument_created", "instrument_identifier", "created_at"),
    )

    order_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    client_order_id: Mapped[str] = mapped_column(String(120), nullable=False)
    instrument_identifier: Mapped[str] = mapped_column(String(120), nullable=False)
    side: Mapped[str] = mapped_column(String(4), nullable=False)
    requested_quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    filled_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    average_fill_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    reference_price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING")
    rejection_reason: Mapped[Optional[str]] = mapped_column(String(240), nullable=True)
    order_type: Mapped[str] = mapped_column(String(20), nullable=False, default="MARKET")
    trigger_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    strategy_id: Mapped[Optional[str]] = mapped_column(String(40), nullable=True, default="THREE_CANDLE")
    broker_reference: Mapped[Optional[str]] = mapped_column(String(40), nullable=True, default="PAPER_MODE")
    charges: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False, default=Decimal("0"))
    exit_reason: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class PaperFillRecord(TenantScopedMixin, Base):
    __tablename__ = "paper_fills"
    __table_args__ = (
        UniqueConstraint("user_id", "client_fill_id", name="uq_paper_fill_client_id"),
        CheckConstraint("quantity > 0", name="ck_paper_fill_quantity_positive"),
        CheckConstraint("price > 0", name="ck_paper_fill_price_positive"),
        Index("ix_paper_fills_order_filled", "order_id", "filled_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[str] = mapped_column(String(36), ForeignKey("paper_orders.order_id", ondelete="CASCADE"), nullable=False)
    client_fill_id: Mapped[str] = mapped_column(String(120), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    estimated_cost: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False, default=Decimal("0"))
    filled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PaperPositionRecord(TenantScopedMixin, Base):
    __tablename__ = "paper_positions"
    __table_args__ = (
        CheckConstraint("slot_id IN (1, 2)", name="ck_paper_position_slot_valid"),
        CheckConstraint("quantity >= 0", name="ck_paper_position_quantity_nonnegative"),
        CheckConstraint("status IN ('OPEN', 'CLOSED')", name="ck_paper_position_status"),
        Index(
            "uq_one_open_paper_position",
            "slot_id",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'OPEN'"),
            sqlite_where=text("status = 'OPEN'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slot_id: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    instrument_identifier: Mapped[str] = mapped_column(String(120), nullable=False)
    opening_order_id: Mapped[str] = mapped_column(String(36), ForeignKey("paper_orders.order_id"), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    average_entry_price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    stop_loss_price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    target_price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="OPEN")
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class PaperTradeRecord(TenantScopedMixin, Base):
    __tablename__ = "paper_trades"
    __table_args__ = (
        UniqueConstraint("position_id", name="uq_paper_trade_position"),
        CheckConstraint("entry_quantity > 0 AND exit_quantity >= 0", name="ck_paper_trade_quantity_range"),
        CheckConstraint("status IN ('OPEN', 'CLOSED')", name="ck_paper_trade_status"),
        Index("ix_paper_trades_opened", "opened_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    position_id: Mapped[int] = mapped_column(Integer, ForeignKey("paper_positions.id"), nullable=False)
    instrument_identifier: Mapped[str] = mapped_column(String(120), nullable=False)
    entry_quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    exit_quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    average_entry_price: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    average_exit_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4), nullable=True)
    gross_realized_pnl: Mapped[Decimal] = mapped_column(Numeric(16, 4), nullable=False, default=Decimal("0"))
    brokerage: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False, default=Decimal("0"))
    stt: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False, default=Decimal("0"))
    exchange_txn_charges: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False, default=Decimal("0"))
    gst: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False, default=Decimal("0"))
    stamp_duty: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False, default=Decimal("0"))
    sebi_charges: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False, default=Decimal("0"))
    transaction_costs: Mapped[Decimal] = mapped_column(Numeric(16, 4), nullable=False, default=Decimal("0"))
    net_realized_pnl: Mapped[Decimal] = mapped_column(Numeric(16, 4), nullable=False, default=Decimal("0"))
    exit_reason: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="OPEN")
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
