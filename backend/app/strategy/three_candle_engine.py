"""
Exact 3-Candle Breakout Strategy with Second-Candle High Invalidation.

Rules:
1. Timeframe: Exclusively 5-minute candles.
2. Candle 1 (First Red Candle):
   - C1_CLOSE < C1_OPEN (completed bearish 5m candle).
   - Establishes reference HIGH and LOW.
3. Candle 2 (Break C1 Low, Close Green, Never Break C1 High):
   - Condition A: C2_LOW < C1_LOW (breaks C1 low).
   - Condition B: C2_CLOSE > C2_OPEN (closes green).
   - Condition C: C2_HIGH <= C1_HIGH (MUST NOT break C1 high at ANY POINT).
   - Invalidation: If live price > C1_HIGH at ANY time during Candle 2 formation,
     IMMEDIATELY invalidate setup. Even if Candle 2 later closes green and below C1_HIGH,
     the setup remains invalid.
   - Exact touch (LIVE_PRICE == C1_HIGH) does NOT invalidate.
4. Candle 3 (Breakout Entry):
   - ENTRY_TRIGGER_LEVEL = C2_HIGH.
   - Entry condition: LIVE_PRICE > C2_HIGH (strictly exceeds).
   - Intrabar live tick trigger; do not wait for Candle 3 to close.
   - If Candle 3 expires without breakout, setup EXPIRES. Do not wait for later candles.
5. Stop Loss:
   - STOP_LOSS_LEVEL = C2_LOW (low of setup green candle).
   - Monitored intrabar using live ticks: LIVE_PRICE < C2_LOW.
   - Immediate market exit on trigger.
6. Profit Target:
   - TARGET = (C2_HIGH - C2_LOW) * 80% above breakout level.
   - Monitored intrabar using live ticks: LIVE_PRICE >= TARGET_LEVEL.
   - Dynamic per setup: strictly calculated from Candle 2's range.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any, Optional
from uuid import uuid4

logger = logging.getLogger(__name__)


# Stop loss sits this many points below the Candle 2 low (buffer against a marginal low break).
SL_BUFFER_POINTS = Decimal("0.50")


class ThreeCandleState(StrEnum):
    IDLE = "IDLE"
    FIRST_RED_CANDLE_DETECTED = "FIRST_RED_CANDLE_DETECTED"
    WAITING_FOR_SECOND_CANDLE = "WAITING_FOR_SECOND_CANDLE"
    SECOND_CANDLE_LOW_BREACH_CONFIRMED = "SECOND_CANDLE_LOW_BREACH_CONFIRMED"
    SECOND_CANDLE_MONITORING_HIGH_INVALIDATION = "SECOND_CANDLE_MONITORING_HIGH_INVALIDATION"
    SECOND_GREEN_CANDLE_CLOSE_CONFIRMED = "SECOND_GREEN_CANDLE_CLOSE_CONFIRMED"
    WAITING_FOR_THIRD_CANDLE_BREAKOUT = "WAITING_FOR_THIRD_CANDLE_BREAKOUT"
    ENTRY_TRIGGERED = "ENTRY_TRIGGERED"
    ORDER_PENDING = "ORDER_PENDING"
    POSITION_OPEN = "POSITION_OPEN"
    STOP_LOSS_TRIGGERED = "STOP_LOSS_TRIGGERED"
    TARGET_TRIGGERED = "TARGET_TRIGGERED"
    OTHER_EXIT = "OTHER_EXIT"
    EXIT_ORDER_PENDING = "EXIT_ORDER_PENDING"
    POSITION_CLOSED = "POSITION_CLOSED"
    INVALIDATED = "INVALIDATED"
    EXPIRED = "EXPIRED"


STATUS_MESSAGES = {
    ThreeCandleState.IDLE: "Waiting for first red candle",
    ThreeCandleState.FIRST_RED_CANDLE_DETECTED: "First red candle confirmed",
    ThreeCandleState.WAITING_FOR_SECOND_CANDLE: "Waiting for second candle",
    ThreeCandleState.SECOND_CANDLE_LOW_BREACH_CONFIRMED: "Second candle broke first candle low",
    ThreeCandleState.SECOND_CANDLE_MONITORING_HIGH_INVALIDATION: "Monitoring second candle high",
    ThreeCandleState.SECOND_GREEN_CANDLE_CLOSE_CONFIRMED: "Second candle closed green — SETUP VALID",
    ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT: "Waiting for third candle breakout",
    ThreeCandleState.ENTRY_TRIGGERED: "Breakout detected",
    ThreeCandleState.ORDER_PENDING: "Entry order pending",
    ThreeCandleState.POSITION_OPEN: "Position open",
    ThreeCandleState.STOP_LOSS_TRIGGERED: "Stop loss triggered (C2 Low breached)",
    ThreeCandleState.TARGET_TRIGGERED: "Profit target reached ((C2_HIGH - C2_LOW) * 80%)",
    ThreeCandleState.OTHER_EXIT: "Exit pending",
    ThreeCandleState.EXIT_ORDER_PENDING: "Exit pending",
    ThreeCandleState.POSITION_CLOSED: "Position closed",
    ThreeCandleState.INVALIDATED: "Second candle breached first candle high — SETUP INVALID",
    ThreeCandleState.EXPIRED: "Setup expired",
}


@dataclass
class CandleData:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    timestamp: datetime
    volume: int = 0

    @property
    def is_red(self) -> bool:
        return self.close < self.open

    @property
    def is_green(self) -> bool:
        return self.close > self.open


@dataclass
class ThreeCandleSetup:
    user_id: Optional[str] = None
    setup_id: str = field(default_factory=lambda: str(uuid4()))
    instrument_id: str = "NIFTY"
    timeframe_minutes: int = 5
    state: ThreeCandleState = ThreeCandleState.IDLE
    status_message: str = STATUS_MESSAGES[ThreeCandleState.IDLE]

    # Candle 1
    c1: Optional[CandleData] = None

    # Candle 2
    c2: Optional[CandleData] = None
    c2_low_broken: bool = False
    c2_high_breached: bool = False
    c2_forming: bool = False
    c2_forming_timestamp: Optional[datetime] = None

    # Candle 3
    c3_timestamp: Optional[datetime] = None
    entry_trigger_level: Optional[Decimal] = None  # C2_HIGH
    stop_loss_level: Optional[Decimal] = None      # C2_LOW
    c2_range: Optional[Decimal] = None             # C2_HIGH - C2_LOW
    target_points: Optional[Decimal] = None        # (C2_HIGH - C2_LOW) * 0.80
    target_level: Optional[Decimal] = None         # C2_HIGH + target_points
    c3_breakout_triggered: bool = False

    # Options & Execution
    selected_contract_id: Optional[str] = None
    option_entry_avg_price: Optional[Decimal] = None
    option_live_premium: Optional[Decimal] = None
    option_exit_avg_price: Optional[Decimal] = None
    entry_quantity: Optional[int] = None
    order_id: Optional[str] = None
    exit_order_id: Optional[str] = None

    invalidation_reason: Optional[str] = None
    has_active_position: bool = False
    data_feed_valid: bool = True
    last_tick_price: Optional[Decimal] = None
    last_tick_time: Optional[datetime] = None


class ThreeCandleStrategyEngine:
    """
    State machine implementation of the 3-Candle Breakout Strategy
    with Second-Candle High Invalidation.
    """

    def __init__(self, instrument_id: str = "NIFTY") -> None:
        self.instrument_id = instrument_id
        self.setup = ThreeCandleSetup(instrument_id=instrument_id)
        self.history: list[ThreeCandleSetup] = []

    def set_active_position(self, active: bool) -> None:
        self.setup.has_active_position = active

    def set_data_feed_status(self, is_valid: bool) -> None:
        self.setup.data_feed_valid = is_valid
        if not is_valid:
            if self.setup.state in (
                ThreeCandleState.WAITING_FOR_SECOND_CANDLE,
                ThreeCandleState.SECOND_CANDLE_LOW_BREACH_CONFIRMED,
                ThreeCandleState.SECOND_CANDLE_MONITORING_HIGH_INVALIDATION,
                ThreeCandleState.SECOND_GREEN_CANDLE_CLOSE_CONFIRMED,
                ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT,
            ):
                self._invalidate("Market feed disconnected during setup. Setup cannot be safely verified.")

    def set_selected_contract(self, contract_id: Optional[str]) -> None:
        if self.setup.selected_contract_id and contract_id != self.setup.selected_contract_id:
            if self.setup.state not in (ThreeCandleState.IDLE, ThreeCandleState.POSITION_CLOSED, ThreeCandleState.INVALIDATED, ThreeCandleState.EXPIRED):
                self._invalidate("Selected instrument changed during active setup.")
        self.setup.selected_contract_id = contract_id

    def process_candle(self, candle: CandleData) -> ThreeCandleSetup:
        """
        Process a completed 5-minute candle.
        """
        s = self.setup

        # Guard: Inactive or invalid data feed
        if not s.data_feed_valid:
            return s

        # Guard: Existing position already open -> block starting any new setup
        if s.has_active_position:
            return s

        # State: IDLE or previous setup ended -> Look for Candle 1
        if s.state in (ThreeCandleState.IDLE, ThreeCandleState.INVALIDATED, ThreeCandleState.EXPIRED, ThreeCandleState.POSITION_CLOSED):
            if candle.is_red:
                # Start new setup with Candle 1
                self._start_new_setup(candle)
            return s

        # State: WAITING_FOR_SECOND_CANDLE or forming Candle 2
        if s.state in (
            ThreeCandleState.WAITING_FOR_SECOND_CANDLE,
            ThreeCandleState.SECOND_CANDLE_LOW_BREACH_CONFIRMED,
            ThreeCandleState.SECOND_CANDLE_MONITORING_HIGH_INVALIDATION,
        ):
            if s.c1 is None:
                self._invalidate("Missing Candle 1 reference.")
                return s

            # Check if this completed candle is indeed Candle 2
            expected_time = s.c1.timestamp + timedelta(minutes=5)
            if candle.timestamp < expected_time:
                return s
            if candle.timestamp > expected_time:
                self._invalidate("Candle 2 skipped consecutive 5-minute bar.")
                if candle.is_red:
                    self._start_new_setup(candle)
                return s

            # Rule 6.4: Check if high was breached (even if tick was missed)
            if candle.high > s.c1.high:
                self._invalidate("Second candle breached first candle high — SETUP INVALID")
                s.c2_high_breached = True
                self._restart_from_red(candle)
                return self.setup

            # Rule 6.2: Check if low was broken
            if candle.low >= s.c1.low and not s.c2_low_broken:
                self._invalidate("Candle 2 failed to break Candle 1 low.")
                self._restart_from_red(candle)
                return self.setup

            # Rule 6.3: Check if closed green
            if not candle.is_green:
                self._invalidate("Candle 2 closed red or doji. Must close green.")
                self._restart_from_red(candle)
                return self.setup

            # All Candle 2 conditions PASSED!
            s.c2 = candle
            s.c2_forming = False
            s.c2_low_broken = True
            s.entry_trigger_level = candle.high
            s.stop_loss_level = candle.low - SL_BUFFER_POINTS  # C2 low minus a 0.50-point buffer
            s.c2_range = candle.high - candle.low
            s.target_points = (s.c2_range * Decimal("0.80")).quantize(Decimal("0.05"))
            s.target_level = (candle.high + s.target_points).quantize(Decimal("0.05"))
            s.c3_timestamp = candle.timestamp + timedelta(minutes=5)
            s.state = ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT
            s.status_message = STATUS_MESSAGES[ThreeCandleState.SECOND_GREEN_CANDLE_CLOSE_CONFIRMED]
            logger.info("Candle 2 confirmed valid green setup. Trigger level: %s, SL (C2_LOW): %s, Target (+80%%): %s (%s)",
                        s.entry_trigger_level, s.stop_loss_level, s.target_points, s.target_level)
            return s

        # State: WAITING_FOR_THIRD_CANDLE_BREAKOUT -> Candle 3 completed
        if s.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT:
            if s.c3_timestamp is not None and s.entry_trigger_level is not None and candle.timestamp >= s.c3_timestamp:
                if candle.timestamp > s.c3_timestamp or candle.high <= s.entry_trigger_level:
                    self._expire("The next 5-minute breakout candle expired without breaking C2_HIGH.")
                    if candle.is_red:
                        self._start_new_setup(candle)
                elif not s.c3_breakout_triggered and not s.has_active_position:
                    s.c3_breakout_triggered = True
                    s.state = ThreeCandleState.ENTRY_TRIGGERED
                    s.status_message = STATUS_MESSAGES[ThreeCandleState.ENTRY_TRIGGERED]
                return s

        return s

    def process_tick(self, price: Decimal, timestamp: datetime, is_option_tick: bool = False) -> ThreeCandleSetup:
        """
        Process a real-time live tick for intrabar monitoring.
        """
        s = self.setup
        # Algo stopped: ignore ticks, except to keep protecting an already open position (SL / target).
        if not s.data_feed_valid and not s.has_active_position:
            return s

        if is_option_tick:
            s.option_live_premium = price
            return s

        s.last_tick_price = price
        s.last_tick_time = timestamp

        # -------------------------------------------------------------
        # Tick processing during CANDLE 2 formation
        # -------------------------------------------------------------
        if s.state in (
            ThreeCandleState.WAITING_FOR_SECOND_CANDLE,
            ThreeCandleState.SECOND_CANDLE_LOW_BREACH_CONFIRMED,
            ThreeCandleState.SECOND_CANDLE_MONITORING_HIGH_INVALIDATION,
        ):
            if s.c1 is not None:
                # Rule: Strictly greater than C1_HIGH -> IMMEDIATELY INVALIDATE
                if price > s.c1.high:
                    s.c2_high_breached = True
                    self._invalidate("Second candle breached first candle high — SETUP INVALID")
                    return s

                # Rule: Breaks C1_LOW -> Confirm low breach
                if price < s.c1.low and not s.c2_low_broken:
                    s.c2_low_broken = True
                    s.state = ThreeCandleState.SECOND_CANDLE_MONITORING_HIGH_INVALIDATION
                    s.status_message = STATUS_MESSAGES[ThreeCandleState.SECOND_CANDLE_LOW_BREACH_CONFIRMED]

        # -------------------------------------------------------------
        # Tick processing during CANDLE 3 formation (BREAKOUT ENTRY)
        # -------------------------------------------------------------
        elif s.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT:
            if s.c3_timestamp is not None and timestamp >= s.c3_timestamp + timedelta(minutes=5):
                self._expire("The 5-minute breakout window expired without breaking C2_HIGH.")
                return s
            if s.entry_trigger_level is not None:
                # Rule: Strictly crosses above C2_HIGH
                if price > s.entry_trigger_level:
                    if not s.c3_breakout_triggered and not s.has_active_position:
                        s.c3_breakout_triggered = True
                        s.state = ThreeCandleState.ENTRY_TRIGGERED
                        s.status_message = STATUS_MESSAGES[ThreeCandleState.ENTRY_TRIGGERED]
                        logger.info("Breakout detected! Live price %s > C2_HIGH %s", price, s.entry_trigger_level)

        # -------------------------------------------------------------
        # Tick processing during OPEN POSITION (STOP LOSS & TARGET MONITORING)
        # -------------------------------------------------------------
        elif s.state == ThreeCandleState.POSITION_OPEN:
            if s.stop_loss_level is not None and price <= s.stop_loss_level:
                # Rule: Touches the stop loss (C2_LOW - 0.50) or falls below it -> Immediate Stop Loss Exit
                s.state = ThreeCandleState.STOP_LOSS_TRIGGERED
                s.status_message = STATUS_MESSAGES[ThreeCandleState.STOP_LOSS_TRIGGERED]
                logger.warning("Stop loss triggered! Price %s reached the stop loss %s", price, s.stop_loss_level)
            elif s.target_level is not None and price >= s.target_level:
                # Rule: Reaches or exceeds Profit Target ((C2_HIGH - C2_LOW) * 80%) -> Immediate Target Exit
                s.state = ThreeCandleState.TARGET_TRIGGERED
                s.status_message = STATUS_MESSAGES[ThreeCandleState.TARGET_TRIGGERED]
                logger.info("Profit target triggered! Underlying price %s >= Target %s (+%s pts)", price, s.target_level, s.target_points)

        return s

    def record_entry_order_submitted(self, order_id: str) -> None:
        self.setup.order_id = order_id
        self.setup.state = ThreeCandleState.ORDER_PENDING
        self.setup.status_message = STATUS_MESSAGES[ThreeCandleState.ORDER_PENDING]

    def record_entry_fill(self, fill_price: Decimal, quantity: int) -> None:
        self.setup.option_entry_avg_price = fill_price
        self.setup.entry_quantity = int(quantity)
        self.setup.has_active_position = True
        self.setup.state = ThreeCandleState.POSITION_OPEN
        self.setup.status_message = STATUS_MESSAGES[ThreeCandleState.POSITION_OPEN]
        logger.info("Position opened for %s. Option fill price: %s, Qty: %s, SL: %s, Target: %s",
                    self.setup.selected_contract_id, fill_price, quantity, self.setup.stop_loss_level, self.setup.target_level)

    def record_exit_order_submitted(self, exit_order_id: str) -> None:
        self.setup.exit_order_id = exit_order_id
        self.setup.state = ThreeCandleState.EXIT_ORDER_PENDING
        self.setup.status_message = STATUS_MESSAGES[ThreeCandleState.EXIT_ORDER_PENDING]

    def record_exit_fill(self, exit_fill_price: Decimal) -> None:
        self.setup.option_exit_avg_price = exit_fill_price
        self.setup.has_active_position = False
        self.setup.state = ThreeCandleState.POSITION_CLOSED
        self.setup.status_message = STATUS_MESSAGES[ThreeCandleState.POSITION_CLOSED]
        self._archive_current_setup()

    def _start_new_setup(self, c1_candle: CandleData) -> None:
        self.setup = ThreeCandleSetup(
            user_id=self.setup.user_id,
            instrument_id=self.instrument_id,
            state=ThreeCandleState.WAITING_FOR_SECOND_CANDLE,
            status_message=STATUS_MESSAGES[ThreeCandleState.FIRST_RED_CANDLE_DETECTED],
            c1=c1_candle,
            selected_contract_id=self.setup.selected_contract_id,
            has_active_position=self.setup.has_active_position,
            data_feed_valid=self.setup.data_feed_valid,
            last_tick_price=self.setup.last_tick_price,
            last_tick_time=self.setup.last_tick_time,
            option_live_premium=self.setup.option_live_premium,
        )
        logger.info("Candle 1 detected (Red): High=%s, Low=%s, Open=%s, Close=%s",
                    c1_candle.high, c1_candle.low, c1_candle.open, c1_candle.close)

    def _restart_from_red(self, candle: CandleData) -> None:
        """A red candle that just invalidated Candle 2 becomes the next setup's Candle 1."""
        if candle.is_red:
            self._start_new_setup(candle)

    def _invalidate(self, reason: str) -> None:
        self.setup.state = ThreeCandleState.INVALIDATED
        self.setup.invalidation_reason = reason
        self.setup.status_message = reason
        logger.warning("Setup %s INVALIDATED: %s", self.setup.setup_id, reason)
        self._archive_current_setup()

    def _expire(self, reason: str) -> None:
        self.setup.state = ThreeCandleState.EXPIRED
        self.setup.invalidation_reason = reason
        self.setup.status_message = STATUS_MESSAGES[ThreeCandleState.EXPIRED]
        logger.info("Setup %s EXPIRED: %s", self.setup.setup_id, reason)
        self._archive_current_setup()

    def _archive_current_setup(self) -> None:
        self.history.append(self.setup)

    def get_dashboard_summary(self) -> dict[str, Any]:
        """Format strategy data for dashboard consumption."""
        s = self.setup
        c1_dict = None
        if s.c1:
            c1_dict = {
                "color": "RED",
                "open": str(s.c1.open),
                "high": str(s.c1.high),
                "low": str(s.c1.low),
                "close": str(s.c1.close),
                "timestamp": s.c1.timestamp.isoformat(),
                "volume": s.c1.volume,
            }

        c2_dict = None
        if s.c2:
            c2_dict = {
                "color": "GREEN" if s.c2.is_green else "RED",
                "open": str(s.c2.open),
                "high": str(s.c2.high),
                "low": str(s.c2.low),
                "close": str(s.c2.close),
                "timestamp": s.c2.timestamp.isoformat(),
                "volume": s.c2.volume,
                "c1_low_broken": s.c2_low_broken,
                "c1_high_breached": s.c2_high_breached,
                "validation_result": "VALID" if not s.c2_high_breached and s.c2_low_broken and s.c2.is_green else "INVALID",
            }

        c3_dict = {
            "current_live_price": str(s.last_tick_price) if s.last_tick_price else None,
            "c2_high_breakout_level": str(s.entry_trigger_level) if s.entry_trigger_level else None,
            "breakout_status": "TRIGGERED" if s.c3_breakout_triggered else "WAITING" if s.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT else "NOT_READY",
            "entry_trigger_status": s.state.value,
        }

        pnl = None
        if s.option_entry_avg_price and s.option_live_premium:
            pnl = str(s.option_live_premium - s.option_entry_avg_price)

        position_dict = {
            "selected_ce_contract": s.selected_contract_id,
            "actual_entry_avg_fill": str(s.option_entry_avg_price) if s.option_entry_avg_price else None,
            "strategy_stop_loss_level": str(s.stop_loss_level) if s.stop_loss_level else None,
            "strategy_target_level": str(s.target_level) if s.target_level else None,
            "strategy_target_points": str(s.target_points) if s.target_points else None,
            "target_formula": "(C2_HIGH - C2_LOW) * 80%",
            "live_option_premium": str(s.option_live_premium) if s.option_live_premium else None,
            "current_pnl": pnl,
            "exit_status": s.status_message if s.state in (ThreeCandleState.STOP_LOSS_TRIGGERED, ThreeCandleState.TARGET_TRIGGERED, ThreeCandleState.EXIT_ORDER_PENDING, ThreeCandleState.POSITION_CLOSED) else None,
        }

        return {
            "strategy_name": "Exact 3-Candle Breakout with C2 High Invalidation",
            "state": s.state.value,
            "status_message": s.status_message,
            "timeframe": "5 minutes",
            "candle_1": c1_dict,
            "candle_2": c2_dict,
            "candle_3": c3_dict,
            "position": position_dict,
            "levels": {
                "c1_high": str(s.c1.high) if s.c1 else None,
                "c1_low": str(s.c1.low) if s.c1 else None,
                "c2_high_trigger": str(s.entry_trigger_level) if s.entry_trigger_level else None,
                "c2_low_sl": str(s.stop_loss_level) if s.stop_loss_level else None,
                "c2_range": str(s.c2_range) if s.c2_range else None,
                "target_points": str(s.target_points) if s.target_points else None,
                "target_level": str(s.target_level) if s.target_level else None,
                "target_formula": "(C2_HIGH - C2_LOW) * 80%",
            },
        }


# Global singleton engine instance shared across strategy, market data, and execution
three_candle_engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
