from datetime import datetime, time, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit.service import record_event
from app.execution.models import PaperOrderRecord, PaperPositionRecord, PaperTradeRecord
from app.market_data.models import CandleRecord
from app.portfolio.models import PortfolioAccountRecord
from app.portfolio.schemas import PortfolioAccount, PortfolioAccountUpdate, PortfolioSummary

MARKET_TZ = ZoneInfo("Asia/Kolkata")
CENT = Decimal("0.01")


def get_portfolio_account(db: Session) -> PortfolioAccount:
    record = _account_record(db)
    brokerage = record.brokerage_per_order if record else None
    cost_pct = record.transaction_cost_pct if record else None
    return PortfolioAccount(
        total_capital=record.total_capital if record else None,
        brokerage_per_order=brokerage,
        transaction_cost_pct=cost_pct,
        cost_estimate_configured=brokerage is not None and cost_pct is not None,
    )


def update_portfolio_account(db: Session, settings: PortfolioAccountUpdate) -> PortfolioAccount:
    record = _account_record(db)
    if record is None:
        record = PortfolioAccountRecord()
        db.add(record)
    record.total_capital = settings.total_capital
    record.brokerage_per_order = settings.brokerage_per_order
    record.transaction_cost_pct = settings.transaction_cost_pct
    record_event(db, category="portfolio", event="account_settings_updated",
                 message="Portfolio capital and cost settings updated",
                 details={"total_capital": str(settings.total_capital),
                          "brokerage_per_order": str(settings.brokerage_per_order) if settings.brokerage_per_order is not None else None,
                          "transaction_cost_pct": str(settings.transaction_cost_pct) if settings.transaction_cost_pct is not None else None})
    db.commit()
    db.refresh(record)
    return get_portfolio_account(db)


def estimate_fill_cost(db: Session, order: PaperOrderRecord, quantity: int, price: Decimal) -> Decimal:
    account = _account_record(db)
    if account is None:
        return Decimal("0")
    fixed_brokerage = account.brokerage_per_order or Decimal("0")
    if order.filled_quantity > 0:
        fixed_brokerage = Decimal("0")
    rate = account.transaction_cost_pct or Decimal("0")
    turnover_cost = price * quantity * rate / 100
    return (fixed_brokerage + turnover_cost).quantize(CENT, rounding=ROUND_HALF_UP)


def _account_record(db: Session) -> PortfolioAccountRecord | None:
    user_id = db.info.get("user_id")
    return db.scalar(select(PortfolioAccountRecord).where(
        PortfolioAccountRecord.user_id == user_id if user_id else PortfolioAccountRecord.user_id.is_(None)
    ))


def portfolio_summary(db: Session) -> PortfolioSummary:
    account = get_portfolio_account(db)
    positions = list(db.scalars(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN")))
    closed_positions = int(db.scalar(select(func.count(PaperPositionRecord.id)).where(
        PaperPositionRecord.status == "CLOSED"
    )) or 0)
    pending_buy_orders = list(db.scalars(select(PaperOrderRecord).where(
        PaperOrderRecord.side == "BUY",
        PaperOrderRecord.status.in_(("PENDING", "PARTIALLY_FILLED")),
    )))
    used_capital = sum(
        (position.average_entry_price * position.quantity for position in positions),
        Decimal("0"),
    ) + sum(
        ((order.requested_quantity - order.filled_quantity) * order.reference_price for order in pending_buy_orders),
        Decimal("0"),
    )
    available_capital = (
        max(Decimal("0"), account.total_capital - used_capital)
        if account.total_capital is not None else None
    )

    total_gross = Decimal(db.scalar(select(func.coalesce(func.sum(PaperTradeRecord.gross_realized_pnl), 0))) or 0)
    total_costs = Decimal(db.scalar(select(func.coalesce(func.sum(PaperTradeRecord.transaction_costs), 0))) or 0)
    total_net = total_gross - total_costs
    closed_trades = list(db.scalars(select(PaperTradeRecord).where(PaperTradeRecord.status == "CLOSED")))
    wins = sum(trade.net_realized_pnl > 0 for trade in closed_trades)
    losses = sum(trade.net_realized_pnl < 0 for trade in closed_trades)
    break_even = sum(trade.net_realized_pnl == 0 for trade in closed_trades)
    decided = wins + losses
    win_rate = (
        (Decimal(wins) * 100 / Decimal(decided)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if decided else None
    )

    start = datetime.combine(datetime.now(MARKET_TZ).date(), time.min, tzinfo=MARKET_TZ).astimezone(timezone.utc)
    daily_realized = Decimal(db.scalar(select(func.coalesce(func.sum(PaperTradeRecord.net_realized_pnl), 0)).where(
        PaperTradeRecord.opened_at >= start
    )) or 0)
    mark_price = None
    mark_at = None
    unrealized = None
    daily_unrealized = None
    if positions:
        position = positions[0]
        mark = db.scalar(select(CandleRecord).where(
            CandleRecord.instrument_id == position.instrument_identifier,
            CandleRecord.timeframe_minutes == 1,
        ).order_by(CandleRecord.timestamp.desc()).limit(1))
        if mark:
            mark_price = Decimal(mark.close)
            mark_at = mark.timestamp
            if mark_at.tzinfo is None or mark_at.utcoffset() is None:
                mark_at = mark_at.replace(tzinfo=timezone.utc)
            unrealized = (mark_price - position.average_entry_price) * position.quantity
            daily_unrealized = unrealized
    daily_pnl = daily_realized + (daily_unrealized or Decimal("0"))

    return PortfolioSummary(
        total_capital=account.total_capital,
        available_capital=available_capital,
        used_capital=used_capital.quantize(CENT, rounding=ROUND_HALF_UP),
        open_positions=positions,
        closed_positions=closed_positions,
        realized_gross_pnl=total_gross,
        realized_pnl=total_net,
        unrealized_pnl=unrealized,
        daily_realized_pnl=daily_realized,
        daily_unrealized_pnl=daily_unrealized,
        daily_pnl=daily_pnl,
        winning_trades=wins,
        losing_trades=losses,
        break_even_trades=break_even,
        win_rate_pct=win_rate,
        brokerage_and_cost_estimate=total_costs,
        cost_estimate_configured=account.cost_estimate_configured,
        latest_mark_price=mark_price,
        latest_mark_at=mark_at,
    )
