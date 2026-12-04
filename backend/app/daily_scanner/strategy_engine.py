"""
Daily Chart Pattern Strategy State Machine & Engine.
Strategy Version: DAILY_THREE_CANDLE_BREAKOUT_V1
Strictly isolated from all order execution pipelines.
Generates BUY SIGNALS ONLY.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Optional, Tuple, Dict, Any
import logging

logger = logging.getLogger(__name__)

STRATEGY_VERSION = "DAILY_THREE_CANDLE_BREAKOUT_V1"


class DailyStrategyState(str, Enum):
    IDLE = "IDLE"
    FIRST_RED_DAY_CONFIRMED = "FIRST_RED_DAY_CONFIRMED"
    WAITING_FOR_DAY_2 = "WAITING_FOR_DAY_2"
    DAY_2_LOW_BREAK_CONFIRMED = "DAY_2_LOW_BREAK_CONFIRMED"
    DAY_2_HIGH_INVALIDATION_MONITORING = "DAY_2_HIGH_INVALIDATION_MONITORING"
    DAY_2_GREEN_CLOSE_CONFIRMED = "DAY_2_GREEN_CLOSE_CONFIRMED"
    WAITING_FOR_DAY_3_BREAKOUT = "WAITING_FOR_DAY_3_BREAKOUT"
    BUY_SIGNAL_GENERATED = "BUY_SIGNAL_GENERATED"
    SIGNAL_ACTIVE = "SIGNAL_ACTIVE"
    STOP_LOSS_TRIGGERED = "STOP_LOSS_TRIGGERED"
    EXPIRED = "EXPIRED"
    INVALIDATED = "INVALIDATED"
    DATA_UNVERIFIED = "DATA_UNVERIFIED"


@dataclass
class DailyCandle:
    candle_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int = 0

    @property
    def is_red(self) -> bool:
        return self.close < self.open

    @property
    def is_green(self) -> bool:
        return self.close > self.open

    @property
    def is_doji(self) -> bool:
        return self.close == self.open


class DailyThreeCandleEngine:
    """
    Independent State Machine for a single stock setup over 1-Day (Daily) candles.
    """

    def __init__(self, symbol: str, instrument_token: str, user_id: str | None = None) -> None:
        self.symbol = symbol
        self.instrument_token = instrument_token
        self.user_id = user_id
        self.strategy_version = STRATEGY_VERSION

        self.state: DailyStrategyState = DailyStrategyState.IDLE
        self.status_message: str = "Awaiting first red daily candle"

        # Day 1 Reference
        self.d1: Optional[DailyCandle] = None

        # Day 2 Reference & Tracking
        self.d2: Optional[DailyCandle] = None
        self.d2_forming: bool = False
        self.d2_low_broken: bool = False
        self.d2_high_breached: bool = False

        # Day 3 Monitoring
        self.entry_trigger_level: Optional[Decimal] = None  # D2_HIGH
        self.stop_loss_level: Optional[Decimal] = None      # D2_LOW
        self.d3_date: Optional[date] = None
        self.d3_breakout_triggered: bool = False

        # Live monitoring tracking
        self.current_live_price: Optional[Decimal] = None
        self.last_tick_time: Optional[datetime] = None
        self.feed_connected: bool = True

    @property
    def fingerprint(self) -> str:
        d1_str = self.d1.candle_date.isoformat() if self.d1 else "none"
        d2_str = self.d2.candle_date.isoformat() if self.d2 else "none"
        return f"{self.symbol}_{d1_str}_{d2_str}_{self.strategy_version}"

    def reset(self, reason: str = "Engine reset") -> None:
        """Reset state machine to IDLE."""
        self.state = DailyStrategyState.IDLE
        self.status_message = reason
        self.d1 = None
        self.d2 = None
        self.d2_forming = False
        self.d2_low_broken = False
        self.d2_high_breached = False
        self.entry_trigger_level = None
        self.stop_loss_level = None
        self.d3_date = None
        self.d3_breakout_triggered = False

    def invalidate(self, reason: str) -> None:
        """Transitions to INVALIDATED state."""
        self.state = DailyStrategyState.INVALIDATED
        self.status_message = f"Setup invalidated: {reason}"
        logger.info("[%s] Daily Setup INVALIDATED: %s", self.symbol, reason)

    def mark_unverified(self, reason: str) -> None:
        """Transitions to DATA_UNVERIFIED when feed disconnection causes data gap."""
        self.state = DailyStrategyState.DATA_UNVERIFIED
        self.status_message = f"Data unverified: {reason}"
        logger.warning("[%s] Daily Setup DATA_UNVERIFIED: %s", self.symbol, reason)

    def process_completed_daily_candle(self, candle: DailyCandle) -> DailyStrategyState:
        """
        Processes an exchange-aligned completed daily candle for the stock.
        """
        # 1. State: IDLE, INVALIDATED, EXPIRED, STOP_LOSS_TRIGGERED -> Look for Day 1
        if self.state in (
            DailyStrategyState.IDLE,
            DailyStrategyState.INVALIDATED,
            DailyStrategyState.EXPIRED,
            DailyStrategyState.STOP_LOSS_TRIGGERED,
        ):
            if candle.is_red:
                # Valid Day 1 Red Candle Detected
                self.d1 = candle
                self.d2 = None
                self.d2_forming = False
                self.d2_low_broken = False
                self.d2_high_breached = False
                self.state = DailyStrategyState.FIRST_RED_DAY_CONFIRMED
                self.status_message = (
                    f"Day 1 RED candle confirmed on {candle.candle_date} "
                    f"(High: {candle.high}, Low: {candle.low}, Close: {candle.close})"
                )
                logger.info("[%s] Day 1 Red candle confirmed on %s", self.symbol, candle.candle_date)
            return self.state

        # 2. State: FIRST_RED_DAY_CONFIRMED or WAITING_FOR_DAY_2 -> Process Day 2 completion
        if self.state in (
            DailyStrategyState.FIRST_RED_DAY_CONFIRMED,
            DailyStrategyState.WAITING_FOR_DAY_2,
            DailyStrategyState.DAY_2_LOW_BREAK_CONFIRMED,
            DailyStrategyState.DAY_2_HIGH_INVALIDATION_MONITORING,
        ):
            if self.d1 is None:
                self.invalidate("Missing Day 1 candle reference")
                return self.state

            # Ensure candle is subsequent day
            if candle.candle_date <= self.d1.candle_date:
                return self.state

            # Rule 4.Condition C: Check if high was breached (even if tick was missed)
            if candle.high > self.d1.high or self.d2_high_breached:
                self.d2_high_breached = True
                self.invalidate(
                    f"Day 2 high ({candle.high}) breached Day 1 high ({self.d1.high}) — SETUP INVALID"
                )
                return self.state

            # Rule 4.Condition A: Must break Day 1 LOW
            if candle.low >= self.d1.low and not self.d2_low_broken:
                self.invalidate(
                    f"Day 2 low ({candle.low}) failed to break Day 1 low ({self.d1.low})"
                )
                return self.state

            # Rule 4.Condition B: Must close GREEN
            if not candle.is_green:
                self.invalidate(
                    f"Day 2 closed red or doji (Open: {candle.open}, Close: {candle.close}). Must close green."
                )
                return self.state

            # ALL DAY 2 CONDITIONS SATISFIED!
            self.d2 = candle
            self.d2_forming = False
            self.d2_low_broken = True
            self.entry_trigger_level = candle.high
            self.stop_loss_level = candle.low
            self.state = DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED
            self.status_message = (
                f"Day 2 valid GREEN setup confirmed on {candle.candle_date}. "
                f"Breakout Trigger Level: {self.entry_trigger_level}, Stop Loss Level: {self.stop_loss_level}"
            )
            logger.info("[%s] Day 2 setup valid. Trigger: %s, SL: %s", self.symbol, self.entry_trigger_level, self.stop_loss_level)
            return self.state

        # 3. State: DAY_2_GREEN_CLOSE_CONFIRMED or WAITING_FOR_DAY_3_BREAKOUT -> Day 3 completed
        if self.state in (
            DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED,
            DailyStrategyState.WAITING_FOR_DAY_3_BREAKOUT,
        ):
            # If Day 3 candle completed without intrabar breakout, setup expires
            if not self.d3_breakout_triggered and self.entry_trigger_level is not None:
                if candle.high <= self.entry_trigger_level:
                    self.state = DailyStrategyState.EXPIRED
                    self.status_message = (
                        f"Day 3 completed on {candle.candle_date} without breaking D2_HIGH ({self.entry_trigger_level}). "
                        f"Day 3 High: {candle.high}. Setup EXPIRED."
                    )
                    logger.info("[%s] Day 3 expired without breakout", self.symbol)
                    return self.state

        # 4. State: SIGNAL_ACTIVE -> Check Day 3 / Subsequent day SL breach
        if self.state in (DailyStrategyState.BUY_SIGNAL_GENERATED, DailyStrategyState.SIGNAL_ACTIVE):
            if self.stop_loss_level is not None and candle.low < self.stop_loss_level:
                self.state = DailyStrategyState.STOP_LOSS_TRIGGERED
                self.status_message = (
                    f"Price breached Stop Loss level ({self.stop_loss_level}) on {candle.candle_date}. "
                    f"Low: {candle.low}. (INFORMATIONAL SIGNAL ONLY — NO ORDER PLACED)"
                )
                logger.info("[%s] Stop Loss Triggered on daily candle: %s", self.symbol, candle.low)
                return self.state

        return self.state

    def process_live_tick(self, price: Decimal, tick_time: datetime | None = None) -> Tuple[DailyStrategyState, Optional[Dict[str, Any]]]:
        """
        Evaluates live market tick against active daily setup.
        - Day 2 monitoring: immediate invalidation if LIVE_PRICE > D1_HIGH.
        - Day 3 monitoring: immediate BUY SIGNAL if LIVE_PRICE > D2_HIGH (strict breakout).
        - Active signal monitoring: mark STOP_LOSS_TRIGGERED if LIVE_PRICE < D2_LOW.
        Returns (new_state, signal_dict_if_generated).
        """
        self.current_live_price = price
        self.last_tick_time = tick_time or datetime.now(timezone.utc)
        generated_signal: Optional[Dict[str, Any]] = None

        # -------------------------------------------------------------
        # Day 2 High Invalidation Check
        # -------------------------------------------------------------
        if self.state in (
            DailyStrategyState.FIRST_RED_DAY_CONFIRMED,
            DailyStrategyState.WAITING_FOR_DAY_2,
            DailyStrategyState.DAY_2_LOW_BREAK_CONFIRMED,
            DailyStrategyState.DAY_2_HIGH_INVALIDATION_MONITORING,
        ):
            if self.d1:
                # Rule 4.C: If live price exceeds D1_HIGH at any time during Day 2 -> Invalidate immediately!
                if price > self.d1.high:
                    self.d2_high_breached = True
                    self.invalidate(
                        f"Live price ({price}) exceeded Day 1 high ({self.d1.high}) during Day 2 formation."
                    )
                    return self.state, None

                # Rule 4.A: Low break check
                if price < self.d1.low:
                    self.d2_low_broken = True
                    if self.state != DailyStrategyState.DAY_2_LOW_BREAK_CONFIRMED:
                        self.state = DailyStrategyState.DAY_2_LOW_BREAK_CONFIRMED
                        self.status_message = f"Day 2 broke Day 1 low ({self.d1.low}). Monitoring for D1 High breach & green close."

        # -------------------------------------------------------------
        # Day 3 Intrabar Breakout Trigger Check
        # -------------------------------------------------------------
        elif self.state in (
            DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED,
            DailyStrategyState.WAITING_FOR_DAY_3_BREAKOUT,
        ):
            if self.entry_trigger_level is not None:
                # Rule 4: Strict breakout: LIVE_PRICE > D2_HIGH (mere touch is NOT breakout)
                if price > self.entry_trigger_level:
                    self.d3_breakout_triggered = True
                    self.state = DailyStrategyState.BUY_SIGNAL_GENERATED
                    self.status_message = (
                        f"BUY SIGNAL GENERATED! Live price ({price}) broke strictly above D2_HIGH ({self.entry_trigger_level}). "
                        f"Stop Loss Reference: {self.stop_loss_level}. (SIGNAL ONLY — ZERO TRADES EXECUTED)"
                    )
                    logger.info("[%s] %s", self.symbol, self.status_message)

                    dist_pct = ((price - self.entry_trigger_level) / self.entry_trigger_level * Decimal("100")).quantize(Decimal("0.01"))
                    signal_id = f"SIG_DLY_{self.symbol}_{self.last_tick_time.strftime('%Y%m%d%H%M%S')}"

                    tick_date = self.last_tick_time.date()
                    self.d3_date = tick_date
                    generated_signal = {
                        "signal_id": signal_id,
                        "symbol": self.symbol,
                        "instrument_token": self.instrument_token,
                        "strategy_version": self.strategy_version,
                        "signal_timestamp": self.last_tick_time,
                        "d1_date": self.d1.candle_date if self.d1 else tick_date,
                        "d2_date": self.d2.candle_date if self.d2 else tick_date,
                        "d3_date": tick_date,
                        "d1_high": self.d1.high if self.d1 else Decimal("0"),
                        "d1_low": self.d1.low if self.d1 else Decimal("0"),
                        "d2_high": self.d2.high if self.d2 else Decimal("0"),
                        "d2_low": self.d2.low if self.d2 else Decimal("0"),
                        "entry_trigger_price": self.entry_trigger_level,
                        "stop_loss_reference": self.stop_loss_level,
                        "current_price": price,
                        "distance_from_trigger_pct": dist_pct,
                        "status": "BUY_SIGNAL_GENERATED",
                        "status_reason": self.status_message,
                        "data_source": "ANGEL_ONE_SMARTAPI",
                    }

                    # Transition immediately to SIGNAL_ACTIVE for monitoring
                    self.state = DailyStrategyState.SIGNAL_ACTIVE
                    return self.state, generated_signal

        # -------------------------------------------------------------
        # Active Signal Stop-Loss Monitoring
        # -------------------------------------------------------------
        elif self.state in (DailyStrategyState.BUY_SIGNAL_GENERATED, DailyStrategyState.SIGNAL_ACTIVE):
            if self.stop_loss_level is not None and price < self.stop_loss_level:
                self.state = DailyStrategyState.STOP_LOSS_TRIGGERED
                self.status_message = (
                    f"Signal STOP LOSS TRIGGERED. Live price ({price}) fell below D2_LOW ({self.stop_loss_level}). "
                    f"(INFORMATIONAL ONLY — NO BROKER ORDER SUBMITTED)"
                )
                logger.info("[%s] %s", self.symbol, self.status_message)
                return self.state, None

        return self.state, None

    def handle_feed_disconnect(self, during_day: int = 2) -> None:
        """
        Disconnection safety guard.
        If connection dropped during Day 2, do not assume D1_HIGH wasn't breached.
        """
        self.feed_connected = False
        if during_day == 2 and self.state in (
            DailyStrategyState.FIRST_RED_DAY_CONFIRMED,
            DailyStrategyState.WAITING_FOR_DAY_2,
            DailyStrategyState.DAY_2_LOW_BREAK_CONFIRMED,
        ):
            self.mark_unverified("Live market data feed disconnected during Day 2 formation. Invalidation status unverified.")
        elif during_day == 3 and self.state in (
            DailyStrategyState.DAY_2_GREEN_CLOSE_CONFIRMED,
            DailyStrategyState.WAITING_FOR_DAY_3_BREAKOUT,
        ):
            self.mark_unverified("Live market data feed disconnected during Day 3 breakout monitoring.")
