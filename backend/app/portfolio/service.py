from dataclasses import dataclass
from datetime import datetime, time, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit.service import record_event
from app.execution.models import PaperOrderRecord, PaperPositionRecord, PaperTradeRecord
from app.market_data.models import CandleRecord
from app.portfolio.models import PaperDailyPnlResetRecord, PortfolioAccountRecord
from app.portfolio.schemas import PortfolioAccount, PortfolioAccountUpdate, PortfolioSummary

MARKET_TZ = ZoneInfo("Asia/Kolkata")
CENT = Decimal("0.01")


@dataclass
class FnoChargesBreakdown:
    brokerage: Decimal
    stt: Decimal
    exchange_txn: Decimal
    sebi_charges: Decimal
    stamp_duty: Decimal
    gst: Decimal
    total_charges: Decimal


def calculate_fno_charges(
    side: str,
    quantity: int,
    price: Decimal,
    brokerage_flat: Decimal = Decimal("20.00"),
    custom_cost_pct: Decimal | None = None,
) -> FnoChargesBreakdown:
    """
    Calculate statutory Indian F&O (Options) charges for NIFTY CE/PE orders.
    Charges include:
      1. Brokerage: ₹20 flat per executed order
      2. STT (Securities Transaction Tax): 0.1% on SELL turnover
      3. Exchange Txn Charges (NSE): 0.05% on turnover
      4. SEBI Turnover Charges: ₹10/crore (0.0001%)
      5. Stamp Duty: 0.003% on BUY turnover
      6. GST: 18% on (Brokerage + Txn Charges + SEBI)
    """
    turnover = price * quantity
    if custom_cost_pct is not None:
        turnover_cost = (turnover * (custom_cost_pct / Decimal("100"))).quantize(CENT, rounding=ROUND_HALF_UP)
        return FnoChargesBreakdown(
            brokerage=brokerage_flat,
            stt=Decimal("0.00"),
            exchange_txn=turnover_cost,
            sebi_charges=Decimal("0.00"),
            stamp_duty=Decimal("0.00"),
            gst=Decimal("0.00"),
            total_charges=(brokerage_flat + turnover_cost).quantize(CENT, rounding=ROUND_HALF_UP),
        )

    # Standard Statutory Indian Options Rates
    brokerage = brokerage_flat
    stt = (turnover * Decimal("0.001")).quantize(CENT, rounding=ROUND_HALF_UP) if side.upper() == "SELL" else Decimal("0.00")
    exchange_txn = (turnover * Decimal("0.0005")).quantize(CENT, rounding=ROUND_HALF_UP)
    sebi_charges = (turnover * Decimal("0.000001")).quantize(CENT, rounding=ROUND_HALF_UP)
    stamp_duty = (turnover * Decimal("0.00003")).quantize(CENT, rounding=ROUND_HALF_UP) if side.upper() == "BUY" else Decimal("0.00")
    gst = ((brokerage + exchange_txn + sebi_charges) * Decimal("0.18")).quantize(CENT, rounding=ROUND_HALF_UP)

    total = (brokerage + stt + exchange_txn + sebi_charges + stamp_duty + gst).quantize(CENT, rounding=ROUND_HALF_UP)
    return FnoChargesBreakdown(
        brokerage=brokerage,
        stt=stt,
        exchange_txn=exchange_txn,
        sebi_charges=sebi_charges,
        stamp_duty=stamp_duty,
        gst=gst,
        total_charges=total,
    )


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
    fixed_brokerage = Decimal("20.00")
    cost_pct = None
    if account is not None:
        if account.brokerage_per_order is not None:
            fixed_brokerage = account.brokerage_per_order
        cost_pct = account.transaction_cost_pct
    
    if order.filled_quantity > 0:
        fixed_brokerage = Decimal("0.00")

    breakdown = calculate_fno_charges(order.side, quantity, price, brokerage_flat=fixed_brokerage, custom_cost_pct=cost_pct)
    return breakdown.total_charges


def reset_virtual_capital(db: Session, starting_capital: Decimal = Decimal("100000.00")) -> PortfolioSummary:
    """
    Cancel pending paper orders, close open positions and trades,
    and reset portfolio starting capital to specified amount.
    Requires explicit user confirmation.
    """
    # 1. Cancel pending paper orders
    pending = list(db.scalars(
        select(PaperOrderRecord).where(PaperOrderRecord.status.in_(("PENDING", "PARTIALLY_FILLED")))
    ))
    for o in pending:
        o.status = "CANCELLED"
        o.rejection_reason = "Cancelled due to virtual capital reset"

    # 2. Close open positions
    now = datetime.now(timezone.utc)
    open_positions = list(db.scalars(
        select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN")
    ))
    for pos in open_positions:
        pos.status = "CLOSED"
        pos.closed_at = now

    # 3. Close open trades
    open_trades = list(db.scalars(
        select(PaperTradeRecord).where(PaperTradeRecord.status == "OPEN")
    ))
    for tr in open_trades:
        tr.status = "CLOSED"
        tr.closed_at = now

    # 4. Update portfolio account record
    record = _account_record(db)
    if record is None:
        record = PortfolioAccountRecord(total_capital=starting_capital)
        db.add(record)
    else:
        record.total_capital = starting_capital

    # 5. Reset strategy active state for the authenticated user
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    try:
        from app.strategy.three_candle_engine import three_candle_engine, ThreeCandleState
        from app.strategy.user_strategy_registry import get_user_strategy_engine
        from app.strategy.three_candle_service import persist_strategy_setup
        user_engine = get_user_strategy_engine(user_id, db=db) if user_id else three_candle_engine
        if user_engine.setup.has_active_position:
            user_engine.setup.has_active_position = False
            user_engine.setup.state = ThreeCandleState.IDLE
            user_engine.setup.status_message = "Strategy reset due to virtual capital reset"
            persist_strategy_setup(db, user_engine.setup)
    except Exception:
        pass

    record_event(
        db,
        category="portfolio",
        event="virtual_capital_reset",
        message=f"Paper trading virtual capital reset to ₹{starting_capital:,.2f}",
        details={"starting_capital": str(starting_capital)},
    )
    db.commit()
    return portfolio_summary(db)


def _daily_pnl_reset(db: Session) -> PaperDailyPnlResetRecord | None:
    """Today's paper Daily P&L reset for the user, if any (a reset from an earlier day is ignored)."""
    user_id = db.info.get("user_id")
    rec = db.scalar(select(PaperDailyPnlResetRecord).where(
        PaperDailyPnlResetRecord.user_id == user_id if user_id else PaperDailyPnlResetRecord.user_id.is_(None)
    ))
    if rec is None or rec.session_date != datetime.now(MARKET_TZ).date():
        return None
    return rec


def daily_pnl_reset_at(db: Session) -> datetime | None:
    """When today's paper Daily P&L was reset (None if not reset today)."""
    rec = _daily_pnl_reset(db)
    if rec is None:
        return None
    return rec.reset_at if rec.reset_at.tzinfo else rec.reset_at.replace(tzinfo=timezone.utc)


def reset_daily_pnl(db: Session) -> PortfolioSummary:
    """
    PAPER mode: set today's Daily P&L back to 0.00. Nothing is deleted: today's current Daily P&L
    becomes the baseline, so the card shows only the change from now on. Resets at the next day.
    """
    current = portfolio_summary(db)
    existing = _daily_pnl_reset(db)
    # current.daily_pnl already has any earlier reset subtracted; the new baseline is the raw value.
    raw_daily = current.daily_pnl + (Decimal(existing.baseline) if existing is not None else Decimal("0"))
    user_id = db.info.get("user_id")
    rec = db.scalar(select(PaperDailyPnlResetRecord).where(
        PaperDailyPnlResetRecord.user_id == user_id if user_id else PaperDailyPnlResetRecord.user_id.is_(None)
    ))
    if rec is None:
        rec = PaperDailyPnlResetRecord(user_id=user_id)
        db.add(rec)
    rec.session_date = datetime.now(MARKET_TZ).date()
    rec.baseline = raw_daily
    rec.reset_at = datetime.now(timezone.utc)
    record_event(
        db,
        category="portfolio",
        event="paper_daily_pnl_reset",
        message=f"Paper Daily P&L reset to ₹0.00 (was ₹{current.daily_pnl:,.2f})",
        details={"previous_daily_pnl": str(current.daily_pnl)},
    )
    db.commit()
    return portfolio_summary(db)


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
    reserved_funds = sum(
        ((order.requested_quantity - order.filled_quantity) * order.reference_price for order in pending_buy_orders),
        Decimal("0"),
    ).quantize(CENT, rounding=ROUND_HALF_UP)
    position_funds = sum(
        (position.average_entry_price * position.quantity for position in positions),
        Decimal("0"),
    ).quantize(CENT, rounding=ROUND_HALF_UP)
    used_capital = (position_funds + reserved_funds).quantize(CENT, rounding=ROUND_HALF_UP)

    available_capital = (
        max(Decimal("0"), account.total_capital - used_capital).quantize(CENT, rounding=ROUND_HALF_UP)
        if account.total_capital is not None else None
    )

    now_ist = datetime.now(MARKET_TZ)
    start = datetime.combine(now_ist.date(), time.min, tzinfo=MARKET_TZ).astimezone(timezone.utc)
    month_start = datetime.combine(now_ist.date().replace(day=1), time.min, tzinfo=MARKET_TZ).astimezone(timezone.utc)
    trade_rows = db.execute(
        select(
            PaperTradeRecord.status,
            PaperTradeRecord.gross_realized_pnl,
            PaperTradeRecord.transaction_costs,
            PaperTradeRecord.net_realized_pnl,
            PaperTradeRecord.closed_at,
        )
    ).all()
    total_gross = Decimal("0")
    total_costs = Decimal("0")
    wins = 0
    losses = 0
    break_even = 0
    daily_realized = Decimal("0")
    for tr_status, tr_gross, tr_costs, tr_net, tr_closed_at in trade_rows:
        total_gross += Decimal(tr_gross or 0)
        total_costs += Decimal(tr_costs or 0)
        if tr_status == "CLOSED":
            net_val = Decimal(tr_net or 0)
            if tr_closed_at is not None:
                closed_utc = tr_closed_at if tr_closed_at.tzinfo else tr_closed_at.replace(tzinfo=timezone.utc)
                if closed_utc >= month_start:
                    if net_val > 0:
                        wins += 1
                    elif net_val < 0:
                        losses += 1
                    else:
                        break_even += 1
                if closed_utc >= start:
                    daily_realized += net_val
    total_net = total_gross - total_costs
    decided = wins + losses
    win_rate = (
        (Decimal(wins) * 100 / Decimal(decided)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if decided else None
    )
    mark_price = None
    mark_at = None
    unrealized = None
    daily_unrealized = None
    if positions:
        total_unrealized = Decimal("0")
        has_any_mark = False
        try:
            from app.market_data.angel_one_feed import angel_one_feed
            from app.market_data.candle_aggregator import candle_aggregator
            from app.options.live_market_service import live_option_service
        except Exception:
            angel_one_feed = None  # type: ignore[assignment]
            candle_aggregator = None  # type: ignore[assignment]
            live_option_service = None  # type: ignore[assignment]

        for idx, position in enumerate(positions):
            pos_mark: Decimal | None = None
            pos_mark_at: datetime | None = None

            # Check live in-memory tick LTP first for real-time sub-second unrealized P&L
            if candle_aggregator is not None:
                agg_ltp = candle_aggregator._last_ltp.get(position.instrument_identifier)
                if agg_ltp is not None and agg_ltp > 0:
                    pos_mark = Decimal(agg_ltp)
                    pos_mark_at = candle_aggregator._last_tick_time.get(position.instrument_identifier)
            if pos_mark is None and angel_one_feed is not None:
                sym_ltp = angel_one_feed.last_ltp.get(position.instrument_identifier)
                if sym_ltp is None and live_option_service is not None:
                    inst = live_option_service.get_instrument_by_symbol(position.instrument_identifier)
                    if inst and inst.get("token"):
                        sym_ltp = angel_one_feed.last_ltp.get(str(inst["token"]))
                if sym_ltp is not None and sym_ltp > 0:
                    pos_mark = Decimal(sym_ltp)
                    pos_mark_at = angel_one_feed.last_tick_at

            if pos_mark is None:
                mark = db.scalar(select(CandleRecord).where(
                    CandleRecord.instrument_id == position.instrument_identifier,
                    CandleRecord.timeframe_minutes.in_([1, 5]),
                ).order_by(CandleRecord.timestamp.desc()).limit(1))
                if mark:
                    pos_mark = Decimal(mark.close)
                    pos_mark_at = mark.timestamp

            if pos_mark is not None:
                if pos_mark_at is not None and (pos_mark_at.tzinfo is None or pos_mark_at.utcoffset() is None):
                    pos_mark_at = pos_mark_at.replace(tzinfo=timezone.utc)
                total_unrealized += (pos_mark - position.average_entry_price) * position.quantity
                has_any_mark = True
                if idx == 0:
                    mark_price = pos_mark
                    mark_at = pos_mark_at

        if has_any_mark:
            unrealized = total_unrealized
            daily_unrealized = unrealized
    daily_pnl = daily_realized + (daily_unrealized or Decimal("0"))
    reset = _daily_pnl_reset(db)
    if reset is not None:
        daily_pnl -= Decimal(reset.baseline)
    current_equity = (
        ((account.total_capital or Decimal("0")) + total_net + (unrealized or Decimal("0"))).quantize(CENT, rounding=ROUND_HALF_UP)
    )

    return PortfolioSummary(
        total_capital=account.total_capital,
        available_capital=available_capital,
        used_capital=used_capital,
        reserved_funds=reserved_funds,
        current_equity=current_equity,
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
        total_charges=total_costs,
        cost_estimate_configured=account.cost_estimate_configured,
        latest_mark_price=mark_price,
        latest_mark_at=mark_at,
    )


def pnl_history(db: Session) -> dict:
    """Every closed paper trade's stored P&L, grouped by IST trading day (newest first), with totals.

    Figures are the stored per-trade values (gross, costs, net). A "Reset Daily P&L" only re-bases
    today's Overview figure; it does not change stored trades, so it is reported separately.
    """
    days, totals = trade_days(db.scalars(closed_trades()))
    reset = _daily_pnl_reset(db)
    return {
        "days": days,
        "totals": totals,
        "today_reset": (
            {"date": reset.session_date.isoformat(), "baseline": str(Decimal(reset.baseline).quantize(CENT, rounding=ROUND_HALF_UP))}
            if reset is not None else None
        ),
    }


def closed_trades():
    """Closed paper trades, newest first."""
    return (select(PaperTradeRecord)
            .where(PaperTradeRecord.status == "CLOSED", PaperTradeRecord.closed_at.is_not(None))
            .order_by(PaperTradeRecord.closed_at.desc(), PaperTradeRecord.id.desc()))


def trade_days(rows) -> tuple[list[dict], dict]:
    """(trading days with their trades, newest first; totals) of one user's closed paper trades."""
    days: dict[str, dict] = {}
    totals = {"trades": 0, "wins": 0, "losses": 0, "gross": Decimal("0"), "costs": Decimal("0"), "net": Decimal("0")}
    for tr in rows:
        closed = tr.closed_at if tr.closed_at.tzinfo else tr.closed_at.replace(tzinfo=timezone.utc)
        opened = tr.opened_at if (tr.opened_at is None or tr.opened_at.tzinfo) else tr.opened_at.replace(tzinfo=timezone.utc)
        day_key = closed.astimezone(MARKET_TZ).date().isoformat()
        gross = Decimal(tr.gross_realized_pnl or 0)
        costs = Decimal(tr.transaction_costs or 0)
        net = Decimal(tr.net_realized_pnl or 0)
        day = days.setdefault(day_key, {
            "date": day_key, "trades": 0, "wins": 0, "losses": 0,
            "gross": Decimal("0"), "costs": Decimal("0"), "net": Decimal("0"), "items": [],
        })
        for bucket in (day, totals):
            bucket["trades"] += 1
            bucket["gross"] += gross
            bucket["costs"] += costs
            bucket["net"] += net
            if net > 0:
                bucket["wins"] += 1
            elif net < 0:
                bucket["losses"] += 1
        day["items"].append({
            "id": tr.id,
            "instrument": tr.instrument_identifier,
            "quantity": tr.exit_quantity or tr.entry_quantity,
            "entry_price": str(tr.average_entry_price),
            "exit_price": str(tr.average_exit_price) if tr.average_exit_price is not None else None,
            "gross": str(gross.quantize(CENT, rounding=ROUND_HALF_UP)),
            "costs": str(costs.quantize(CENT, rounding=ROUND_HALF_UP)),
            "net": str(net.quantize(CENT, rounding=ROUND_HALF_UP)),
            "exit_reason": tr.exit_reason,
            "opened_at": opened.isoformat() if opened else None,
            "closed_at": closed.isoformat(),
        })

    def _money(bucket: dict) -> dict:
        out = dict(bucket)
        for key in ("gross", "costs", "net"):
            out[key] = str(bucket[key].quantize(CENT, rounding=ROUND_HALF_UP))
        return out

    return [_money(d) for d in days.values()], _money(totals)
