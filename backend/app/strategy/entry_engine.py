"""Deterministic LL -> LH -> LL -> 5-minute BUY CE setup rules."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from typing import Iterable

from pydantic import BaseModel, ConfigDict, Field

from app.market_data.schemas import Candle
from app.strategy.engine import SwingKind, SwingLabel, SwingPoint


class SetupState(StrEnum):
    WAITING_FOR_FIRST_LL = "WAITING_FOR_FIRST_LL"
    WAITING_FOR_LH = "WAITING_FOR_LH"
    WAITING_FOR_SECOND_LL = "WAITING_FOR_SECOND_LL"
    WAITING_FOR_BREAKOUT = "WAITING_FOR_BREAKOUT"
    BREAKOUT_CONFIRMED = "BREAKOUT_CONFIRMED"
    ENTRY_PENDING = "ENTRY_PENDING"
    POSITION_OPEN = "POSITION_OPEN"
    EXIT_PENDING = "EXIT_PENDING"
    TRADE_CLOSED = "TRADE_CLOSED"
    SETUP_INVALIDATED = "SETUP_INVALIDATED"


class VolumeRule(BaseModel):
    model_config = ConfigDict(frozen=True)

    lookback: int = Field(default=5, ge=1, le=50)
    multiplier: Decimal = Field(default=Decimal("1.0"), gt=0, max_digits=6, decimal_places=3)
    approved: bool = True


class EntrySetup(BaseModel):
    model_config = ConfigDict(frozen=True)

    instrument_identifier: str
    timeframe_minutes: int = 5
    state: SetupState = SetupState.WAITING_FOR_FIRST_LL
    first_ll_price: Decimal | None = None
    first_ll_at: datetime | None = None
    first_ll_confirmed_at: datetime | None = None
    lh_price: Decimal | None = None
    lh_at: datetime | None = None
    lh_confirmed_at: datetime | None = None
    second_ll_price: Decimal | None = None
    second_ll_at: datetime | None = None
    second_ll_confirmed_at: datetime | None = None
    breakout_at: datetime | None = None
    breakout_close: Decimal | None = None
    breakout_volume: int | None = None
    average_previous_volume: Decimal | None = None
    signal_id: str | None = None
    last_processed_candle_at: datetime | None = None
    last_processed_swing_confirmed_at: datetime | None = None
    reason: str | None = None


class BuyCESignal(BaseModel):
    model_config = ConfigDict(frozen=True)

    signal_id: str
    instrument_identifier: str
    selected_contract_id: str
    first_ll_price: Decimal
    first_ll_at: datetime
    lh_price: Decimal
    lh_at: datetime
    second_ll_price: Decimal
    second_ll_at: datetime
    breakout_candle_at: datetime
    breakout_close: Decimal
    breakout_volume: int
    average_previous_volume: Decimal
    generated_at: datetime
    side: str = "BUY_CE"


class EntryProcessResult(BaseModel):
    setup: EntrySetup
    signal: BuyCESignal | None = None
    reason: str | None = None


def apply_confirmed_swings(setup: EntrySetup, swings: Iterable[SwingPoint]) -> EntrySetup:
    """Apply only chronologically confirmed pivots; incomplete future pivots are ignored."""
    result = setup
    ordered = sorted(swings, key=lambda point: (point.confirmed_at, point.pivot_timestamp, point.kind.value))
    for point in ordered:
        if point.confirmed_at.tzinfo is None or point.pivot_timestamp.tzinfo is None:
            raise ValueError("swing timestamps must be timezone aware")
        if result.last_processed_swing_confirmed_at and point.confirmed_at <= result.last_processed_swing_confirmed_at:
            continue
        if result.state == SetupState.WAITING_FOR_FIRST_LL:
            if point.kind == SwingKind.LOW and point.label == SwingLabel.LOWER_LOW:
                result = result.model_copy(update={
                    "state": SetupState.WAITING_FOR_LH,
                    "first_ll_price": Decimal(point.price),
                    "first_ll_at": point.pivot_timestamp,
                    "first_ll_confirmed_at": point.confirmed_at,
                    "reason": "First confirmed lower low stored; waiting for a confirmed lower high.",
                })
        elif result.state == SetupState.WAITING_FOR_LH:
            if (
                point.kind == SwingKind.HIGH
                and point.label == SwingLabel.LOWER_HIGH
                and result.first_ll_confirmed_at is not None
                and point.pivot_timestamp > result.first_ll_at
                and point.confirmed_at > result.first_ll_confirmed_at
            ):
                result = result.model_copy(update={
                    "state": SetupState.WAITING_FOR_SECOND_LL,
                    "lh_price": Decimal(point.price),
                    "lh_at": point.pivot_timestamp,
                    "lh_confirmed_at": point.confirmed_at,
                    "reason": "Confirmed lower high stored as breakout reference; waiting for a lower second low.",
                })
        elif result.state == SetupState.WAITING_FOR_SECOND_LL:
            if (
                point.kind == SwingKind.LOW
                and result.lh_confirmed_at is not None
                and point.pivot_timestamp > result.lh_at
                and point.confirmed_at > result.lh_confirmed_at
            ):
                low_price = Decimal(point.price)
                if result.first_ll_price is None or low_price >= result.first_ll_price:
                    result = result.model_copy(update={
                        "state": SetupState.SETUP_INVALIDATED,
                        "reason": "The next confirmed swing low was not strictly lower than the first LL.",
                    })
                else:
                    result = result.model_copy(update={
                        "state": SetupState.WAITING_FOR_BREAKOUT,
                        "second_ll_price": low_price,
                        "second_ll_at": point.pivot_timestamp,
                        "second_ll_confirmed_at": point.confirmed_at,
                        "reason": "Second lower low confirmed; waiting for a completed bullish close above LH.",
                    })
        result = result.model_copy(update={"last_processed_swing_confirmed_at": point.confirmed_at})
        if result.state in (SetupState.SETUP_INVALIDATED, SetupState.BREAKOUT_CONFIRMED,
                            SetupState.ENTRY_PENDING, SetupState.POSITION_OPEN,
                            SetupState.EXIT_PENDING, SetupState.TRADE_CLOSED):
            break
    return result


def process_completed_candle(
    setup: EntrySetup,
    candle: Candle,
    previous_completed_candles: Iterable[Candle],
    volume_rule: VolumeRule,
    *,
    timeframe_minutes: int,
    is_complete: bool,
    generated_at: datetime | None = None,
) -> EntryProcessResult:
    if timeframe_minutes != 5 or setup.timeframe_minutes != 5:
        raise ValueError("LL-LH BUY CE processing accepts only 5-minute candles")
    if not is_complete:
        return EntryProcessResult(setup=setup, reason="Incomplete candle ignored.")
    candle = candle.as_utc()
    if setup.last_processed_candle_at and candle.timestamp <= setup.last_processed_candle_at:
        return EntryProcessResult(setup=setup, reason="Duplicate or out-of-order candle ignored.")

    next_setup = setup.model_copy(update={"last_processed_candle_at": candle.timestamp})
    if next_setup.state != SetupState.WAITING_FOR_BREAKOUT:
        return EntryProcessResult(setup=next_setup, reason=next_setup.reason)
    if next_setup.second_ll_confirmed_at is None or next_setup.lh_price is None:
        raise ValueError("breakout state is missing a confirmed LL or LH reference")
    candle_close_at = candle.timestamp + timedelta(minutes=5)
    if candle_close_at <= next_setup.second_ll_confirmed_at:
        return EntryProcessResult(setup=next_setup, reason="Breakout candle must close after the second LL confirmation.")
    if candle.close <= next_setup.lh_price or candle.close <= candle.open:
        return EntryProcessResult(setup=next_setup, reason="Waiting for a completed green close strictly above LH.")

    prior = sorted(
        (bar.as_utc() for bar in previous_completed_candles if bar.timestamp < candle.timestamp),
        key=lambda bar: bar.timestamp,
    )
    if len({bar.timestamp for bar in prior}) != len(prior):
        return EntryProcessResult(setup=next_setup, reason="Duplicate prior candle data; breakout volume cannot be verified.")
    prior = prior[-volume_rule.lookback:]
    if candle.volume is None or candle.volume <= 0 or len(prior) != volume_rule.lookback or any(bar.volume <= 0 for bar in prior):
        rejected = next_setup.model_copy(update={
            "state": SetupState.SETUP_INVALIDATED,
            "breakout_at": candle.timestamp,
            "breakout_close": candle.close,
            "breakout_volume": candle.volume,
            "reason": "Breakout rejected: current or previous completed-candle volume is missing, zero, or insufficient.",
        })
        return EntryProcessResult(setup=rejected, reason=rejected.reason)
    expected_step = timedelta(minutes=5)
    if any(later.timestamp - earlier.timestamp != expected_step for earlier, later in zip(prior, prior[1:])):
        rejected = next_setup.model_copy(update={
            "state": SetupState.SETUP_INVALIDATED,
            "breakout_at": candle.timestamp,
            "breakout_close": candle.close,
            "breakout_volume": candle.volume,
            "reason": "Breakout rejected: prior volume candles are not a consecutive 5-minute sequence.",
        })
        return EntryProcessResult(setup=rejected, reason=rejected.reason)
    if candle.timestamp - prior[-1].timestamp != expected_step:
        rejected = next_setup.model_copy(update={
            "state": SetupState.SETUP_INVALIDATED,
            "breakout_at": candle.timestamp,
            "breakout_close": candle.close,
            "breakout_volume": candle.volume,
            "reason": "Breakout rejected: the candle immediately before the breakout is missing.",
        })
        return EntryProcessResult(setup=rejected, reason=rejected.reason)

    average_volume = Decimal(sum(bar.volume for bar in prior)) / Decimal(volume_rule.lookback)
    threshold = average_volume * volume_rule.multiplier
    if not volume_rule.approved:
        pending = next_setup.model_copy(update={
            "state": SetupState.BREAKOUT_CONFIRMED,
            "breakout_at": candle.timestamp,
            "breakout_close": candle.close,
            "breakout_volume": candle.volume,
            "average_previous_volume": average_volume,
            "reason": "Breakout confirmed; volume rule is awaiting explicit approval. No BUY CE signal created.",
        })
        return EntryProcessResult(setup=pending, reason=pending.reason)
    if Decimal(candle.volume) <= threshold:
        rejected = next_setup.model_copy(update={
            "state": SetupState.SETUP_INVALIDATED,
            "breakout_at": candle.timestamp,
            "breakout_close": candle.close,
            "breakout_volume": candle.volume,
            "average_previous_volume": average_volume,
            "reason": f"Breakout rejected: volume must be strictly greater than {threshold}.",
        })
        return EntryProcessResult(setup=rejected, reason=rejected.reason)

    if any(value is None for value in (
        next_setup.first_ll_price, next_setup.first_ll_at, next_setup.lh_at,
        next_setup.second_ll_price, next_setup.second_ll_at,
    )):
        raise ValueError("setup is missing required signal reference values")
    identity = "|".join((
        next_setup.instrument_identifier,
        next_setup.first_ll_at.isoformat(),
        next_setup.lh_at.isoformat(),
        next_setup.second_ll_at.isoformat(),
        candle.timestamp.isoformat(),
    ))
    signal_id = sha256(identity.encode("utf-8")).hexdigest()
    signal = BuyCESignal(
        signal_id=signal_id,
        instrument_identifier=next_setup.instrument_identifier,
        selected_contract_id=next_setup.instrument_identifier,
        first_ll_price=next_setup.first_ll_price,
        first_ll_at=next_setup.first_ll_at,
        lh_price=next_setup.lh_price,
        lh_at=next_setup.lh_at,
        second_ll_price=next_setup.second_ll_price,
        second_ll_at=next_setup.second_ll_at,
        breakout_candle_at=candle.timestamp,
        breakout_close=candle.close,
        breakout_volume=candle.volume,
        average_previous_volume=average_volume,
        generated_at=generated_at or datetime.now(timezone.utc),
    )
    confirmed = next_setup.model_copy(update={
        "state": SetupState.BREAKOUT_CONFIRMED,
        "breakout_at": candle.timestamp,
        "breakout_close": candle.close,
        "breakout_volume": candle.volume,
        "average_previous_volume": average_volume,
        "signal_id": signal_id,
        "reason": "Bullish close, strict LH breakout, and approved volume rule confirmed.",
    })
    return EntryProcessResult(setup=confirmed, signal=signal, reason=confirmed.reason)


def reset_setup(setup: EntrySetup) -> EntrySetup:
    """Start a fresh cycle after invalidation or completed trade, retaining the instrument."""
    if setup.state not in (SetupState.SETUP_INVALIDATED, SetupState.TRADE_CLOSED):
        return setup
    return EntrySetup(
        instrument_identifier=setup.instrument_identifier,
        last_processed_candle_at=setup.last_processed_candle_at,
        last_processed_swing_confirmed_at=setup.last_processed_swing_confirmed_at,
    )
