"""Mode-aware risk inputs shared by the execution bridge, the square-off watchdog and live orders.

PAPER: daily P&L from the paper ledger; square-off at the user's time.
LIVE : daily P&L from the Angel One demat (positions); square-off at the user's time but no later
       than 15:15 IST, before Angel One closes intraday positions by itself.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.risk.engine import daily_loss_limit_hit, effective_square_off_time, square_off_due

logger = logging.getLogger(__name__)
_IST = ZoneInfo("Asia/Kolkata")


def user_is_live(user_id: Optional[str], db: Any = None) -> bool:
    if not user_id:
        return False
    try:
        from app.broker.registry import get_user_broker_registry

        return get_user_broker_registry(user_id, db=db).is_live_trading_enabled()
    except Exception:
        return False


def daily_pnl(db: Any, user_id: Optional[str], is_live: bool) -> Optional[Decimal]:
    """Today's P&L for the mode the user trades in (None in LIVE when the demat cannot be read)."""
    if is_live:
        from app.live_account.service import live_daily_pnl

        return live_daily_pnl(user_id, db)
    from app.portfolio.service import portfolio_summary

    # The day's real P&L: "Reset Daily P&L" only re-bases the Overview figure, never the loss limit.
    summary = portfolio_summary(db)
    return summary.daily_realized_pnl + (summary.daily_unrealized_pnl or Decimal("0"))


def square_off_time_for(risk_settings: Any, is_live: bool):
    return effective_square_off_time(getattr(risk_settings, "square_off_time", None), is_live)


# NIFTY always has a weekly expiry within this many days; a contract list without one is out of date.
_MAX_DAYS_TO_NEAREST_EXPIRY = 8


def _today_ist() -> date:
    return datetime.now(_IST).date()


def is_temporary_block(reason: Optional[str]) -> bool:
    """The check itself could not be made (or the contract list is refreshing): worth asking again."""
    return bool(reason) and reason.startswith(("Daily max loss cannot be checked", "risk check failed", "Contract list is out of date"))


def freeze_block_reason(lots: Any, lot_size: Any) -> Optional[str]:
    """NSE refuses a single order above the freeze quantity."""
    from app.core.config import get_settings

    limit = get_settings().nifty_freeze_quantity
    size = int(lot_size or 65)
    quantity = max(1, int(lots or 1)) * size
    if limit > 0 and quantity > limit:
        return f"{quantity} quantity in one order is above NSE's limit of {limit}: use at most {limit // size} lots"
    return None


def live_contract_block_reason(user_id: Optional[str], symbol: Optional[str], side: Optional[str]) -> Optional[str]:
    """LIVE only: never buy an expired contract, another expiry than the user chose, or a far expiry
    just because the contract list is old."""
    if not symbol or not user_is_live(user_id):
        return None
    from app.options.live_market_service import live_option_service
    from app.strategy.user_strategy_registry import get_user_dual_bindings

    inst = live_option_service.get_instrument_by_symbol(symbol)
    if not inst or not inst.get("expiry_date"):
        return None
    today = _today_ist()
    expiry = date.fromisoformat(str(inst["expiry_date"]))
    if expiry < today:
        return f"{symbol} expired on {expiry:%d %b %Y}: choose the current expiry"
    leg = side or ("PE" if symbol.upper().endswith("PE") else "CE")
    meta = get_user_dual_bindings(user_id).get(leg, {})
    asked = meta.get("requested_expiry") if meta.get("symbol") == symbol else None
    if asked and str(asked) != str(inst["expiry_date"]):
        return f"No contract found for the chosen expiry {asked}; {symbol} belongs to {expiry:%d %b %Y}"
    nearest = live_option_service.nearest_expiry(today)
    too_many = freeze_block_reason(meta.get("lots"), meta.get("lot_size"))
    if too_many:
        return too_many
    if nearest is None or (nearest - today).days > _MAX_DAYS_TO_NEAREST_EXPIRY:
        return "Contract list is out of date (no weekly expiry in it): new entries wait until it is refreshed"
    return None


def new_entry_block_reason(db: Any, user_id: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    """Why a NEW LIVE entry must not be placed now, or None when it may go ahead."""
    from app.risk.service import read_risk_settings

    is_live = user_is_live(user_id, db)
    risk = read_risk_settings(db)
    now = now or datetime.now(timezone.utc)
    if risk.emergency_stop:
        return "Emergency stop is active"
    sq_time = square_off_time_for(risk, is_live)
    if sq_time is not None and square_off_due(now, sq_time):
        return f"Square-off time {sq_time.strftime('%H:%M')} IST reached: no new entries"
    if risk.daily_max_loss is not None:
        pnl = daily_pnl(db, user_id, is_live)
        if pnl is None and is_live:
            # The demat cannot be read: do not open new risk blindly.
            return "Daily max loss cannot be checked (demat P&L unavailable): no new entries"
        if pnl is not None and daily_loss_limit_hit(pnl, risk):
            return f"Daily max loss ₹{risk.daily_max_loss} reached (today ₹{pnl}): no new entries"
    return None
