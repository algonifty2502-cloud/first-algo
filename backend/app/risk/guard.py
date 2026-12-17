"""Mode-aware risk inputs shared by the execution bridge, the square-off watchdog and live orders.

PAPER: daily P&L from the paper ledger; square-off at the user's time.
LIVE : daily P&L from the Angel One demat (positions); square-off at the user's time but no later
       than 15:15 IST, before Angel One closes intraday positions by itself.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from app.risk.engine import daily_loss_limit_hit, effective_square_off_time, square_off_due

logger = logging.getLogger(__name__)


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
