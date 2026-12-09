from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, DateTime, Integer, Numeric, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, TenantScopedMixin


class PortfolioAccountRecord(TenantScopedMixin, Base):
    __tablename__ = "portfolio_account"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_portfolio_account_user"),
        CheckConstraint("total_capital IS NULL OR total_capital > 0", name="ck_portfolio_total_capital_positive"),
        CheckConstraint("brokerage_per_order IS NULL OR brokerage_per_order >= 0", name="ck_portfolio_brokerage_nonnegative"),
        CheckConstraint("transaction_cost_pct IS NULL OR transaction_cost_pct >= 0", name="ck_portfolio_cost_rate_nonnegative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    total_capital: Mapped[Decimal | None] = mapped_column(Numeric(16, 2), nullable=True)
    brokerage_per_order: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    transaction_cost_pct: Mapped[Decimal | None] = mapped_column(Numeric(6, 4), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class PaperDailyPnlResetRecord(TenantScopedMixin, Base):
    """PAPER mode "Reset Daily P&L": today's Daily P&L counts only from this reset onward."""

    __tablename__ = "paper_daily_pnl_reset"
    __table_args__ = (UniqueConstraint("user_id", name="uq_paper_daily_pnl_reset_user"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_date: Mapped[date] = mapped_column(Date, nullable=False)
    baseline: Mapped[Decimal] = mapped_column(Numeric(16, 4), nullable=False)
    reset_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
