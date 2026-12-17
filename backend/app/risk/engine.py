from datetime import datetime, time
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Protocol
from zoneinfo import ZoneInfo

from app.risk.schemas import FillBrackets, PositionSizingResult, RiskSettings

STOP_LOSS_PERCENT = Decimal("10")
PROFIT_TARGET_PERCENT = Decimal("20")
MAX_OPEN_POSITIONS = 1
MARKET_TZ = ZoneInfo("Asia/Kolkata")
PRICE_QUANTUM = Decimal("0.0001")


class RiskRejected(ValueError):
    pass


class MarginValidator(Protocol):
    def required_margin(self, lots: int, lot_size: int, premium: Decimal) -> Decimal: ...


class SimulatedMarginValidator:
    """Paper-only funding check; long-option premium is treated as the full required amount."""

    def required_margin(self, lots: int, lot_size: int, premium: Decimal) -> Decimal:
        return premium * lot_size * lots


def calculate_fill_brackets(
    average_fill_price: Decimal,
    stop_loss_pct: Decimal = STOP_LOSS_PERCENT,
    profit_target_pct: Decimal = PROFIT_TARGET_PERCENT,
) -> FillBrackets:
    if average_fill_price <= 0:
        raise RiskRejected("average fill price must be positive")
    stop = (average_fill_price * (Decimal("1") - Decimal(str(stop_loss_pct)) / 100)).quantize(
        PRICE_QUANTUM, rounding=ROUND_HALF_UP
    )
    target = (average_fill_price * (Decimal("1") + Decimal(str(profit_target_pct)) / 100)).quantize(
        PRICE_QUANTUM, rounding=ROUND_HALF_UP
    )
    return FillBrackets(
        average_fill_price=average_fill_price,
        stop_loss_price=stop,
        target_price=target,
    )


def size_position(
    total_capital: Decimal,
    available_capital: Decimal,
    estimated_premium: Decimal,
    lot_size: int,
    settings: RiskSettings,
    margin_validator: MarginValidator | None = None,
) -> PositionSizingResult:
    if settings.capital_allocation_pct is None:
        raise RiskRejected("capital allocation must be configured before position sizing")
    if total_capital <= 0 or available_capital <= 0 or estimated_premium <= 0 or lot_size <= 0:
        raise RiskRejected("capital, available funds, premium, and lot size must be positive")

    allocation_limit = (total_capital * settings.capital_allocation_pct / 100).quantize(
        Decimal("0.01"), rounding=ROUND_DOWN
    )
    usable_capital = min(available_capital, allocation_limit)
    premium_per_lot = estimated_premium * lot_size
    max_lots = int((usable_capital / premium_per_lot).to_integral_value(rounding=ROUND_DOWN))
    validator = margin_validator or SimulatedMarginValidator()

    for lots in range(max_lots, 0, -1):
        premium_required = premium_per_lot * lots
        margin_required = validator.required_margin(lots, lot_size, estimated_premium)
        if premium_required <= available_capital and margin_required <= available_capital:
            return PositionSizingResult(
                lot_size=lot_size,
                lots=lots,
                quantity=lots * lot_size,
                estimated_premium=estimated_premium,
                premium_required=premium_required,
                margin_required=margin_required,
                allocation_limit=allocation_limit,
            )
    raise RiskRejected("available capital cannot fund one complete lot after margin validation")


def validate_entry(
    open_positions: int,
    total_daily_pnl: Decimal,
    settings: RiskSettings,
) -> None:
    if settings.emergency_stop:
        raise RiskRejected("emergency stop is active")
    if open_positions >= MAX_OPEN_POSITIONS:
        raise RiskRejected("maximum simultaneous open positions reached")
    if daily_loss_limit_hit(total_daily_pnl, settings):
        raise RiskRejected("daily maximum loss reached")


def daily_loss_limit_hit(total_daily_pnl: Decimal, settings: RiskSettings) -> bool:
    return settings.daily_max_loss is not None and total_daily_pnl <= -settings.daily_max_loss


def exit_reason(mark_price: Decimal, brackets: FillBrackets) -> str | None:
    if mark_price <= 0:
        raise RiskRejected("mark price must be positive")
    if mark_price <= brackets.stop_loss_price:
        return "stop_loss"
    if mark_price >= brackets.target_price:
        return "profit_target"
    return None


# Angel One closes intraday (MIS) positions by itself from about 3:15 PM, with extra charges.
# A LIVE algo therefore squares off (and stops taking new entries) no later than this.
LIVE_MIS_SQUARE_OFF_LIMIT = time(15, 15)


def effective_square_off_time(square_off_time: time | None, is_live: bool) -> time | None:
    """The square-off time actually used: the user's time, capped at 15:15 IST in LIVE mode."""
    if not is_live:
        return square_off_time
    if square_off_time is None:
        return LIVE_MIS_SQUARE_OFF_LIMIT
    plain = square_off_time.replace(tzinfo=None)
    return min(plain, LIVE_MIS_SQUARE_OFF_LIMIT)


def square_off_due(now: datetime, square_off_time: time | None) -> bool:
    if square_off_time is None:
        raise RiskRejected("intraday square-off time must be configured before automation starts")
    if now.tzinfo is None or now.utcoffset() is None:
        raise RiskRejected("square-off check requires a timezone-aware timestamp")
    cutoff = square_off_time.replace(tzinfo=None) if square_off_time.tzinfo is not None else square_off_time
    return now.astimezone(MARKET_TZ).time().replace(tzinfo=None) >= cutoff
