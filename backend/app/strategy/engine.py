from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from typing import Iterable, Literal

from pydantic import BaseModel, ConfigDict

from app.market_data.schemas import Candle
from app.strategy.config import SwingConfig


class SwingKind(StrEnum):
    HIGH = "swing_high"
    LOW = "swing_low"


class SwingLabel(StrEnum):
    LOWER_HIGH = "lower_high"
    LOWER_LOW = "lower_low"
    HIGHER_HIGH = "higher_high"
    HIGHER_LOW = "higher_low"
    EQUAL_HIGH = "equal_high"
    EQUAL_LOW = "equal_low"


class SwingPoint(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: SwingKind
    label: SwingLabel | None
    candle_index: int
    pivot_timestamp: datetime
    confirmed_at: datetime
    price: str


class LLHLEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: str
    instrument_id: str
    timeframe_minutes: int
    previous_swing_high_at: datetime
    previous_swing_high_price: str
    lower_low_at: datetime
    lower_low_price: str
    lower_high_at: datetime
    lower_high_price: str
    confirmed_at: datetime
    event_type: Literal["LL_LH_STRUCTURE"] = "LL_LH_STRUCTURE"
    executable: Literal[False] = False
    execution_side: None = None


def detect_swings(
    candles: Iterable[Candle],
    config: SwingConfig,
    timeframe_minutes: int,
) -> list[SwingPoint]:
    if timeframe_minutes not in (1, 5, 15):
        raise ValueError("timeframe_minutes must be 1, 5, or 15")
    ordered = sorted((item.as_utc() for item in candles), key=lambda item: item.timestamp)
    if len({item.timestamp for item in ordered}) != len(ordered):
        raise ValueError("candle timestamps must be unique")

    candidates: list[SwingPoint] = []
    left = config.left_bars
    right = config.right_bars
    interval = timedelta(minutes=timeframe_minutes)
    for index in range(left, len(ordered) - right):
        window = ordered[index - left: index + right + 1]
        high = ordered[index].high
        low = ordered[index].low
        neighbors = [item for offset, item in enumerate(window) if offset != left]
        high_is_unique = sum(item.high == high for item in window) == 1
        low_is_unique = sum(item.low == low for item in window) == 1
        confirmed_at = ordered[index + right].timestamp + interval

        if high_is_unique and all(high > item.high for item in neighbors):
            candidates.append(SwingPoint(
                kind=SwingKind.HIGH,
                label=None,
                candle_index=index,
                pivot_timestamp=ordered[index].timestamp,
                confirmed_at=confirmed_at,
                price=str(high),
            ))
        if low_is_unique and all(low < item.low for item in neighbors):
            candidates.append(SwingPoint(
                kind=SwingKind.LOW,
                label=None,
                candle_index=index,
                pivot_timestamp=ordered[index].timestamp,
                confirmed_at=confirmed_at,
                price=str(low),
            ))

    return _label_swings(candidates)


def _label_swings(points: list[SwingPoint]) -> list[SwingPoint]:
    highs: list[SwingPoint] = []
    lows: list[SwingPoint] = []
    labelled: list[SwingPoint] = []
    for point in sorted(points, key=lambda item: (item.pivot_timestamp, item.kind.value)):
        prior = highs if point.kind == SwingKind.HIGH else lows
        if not prior:
            label = None
        else:
            current_price = Decimal(point.price)
            previous_price = Decimal(prior[-1].price)
            if point.kind == SwingKind.HIGH:
                label = (
                    SwingLabel.LOWER_HIGH if current_price < previous_price else
                    SwingLabel.HIGHER_HIGH if current_price > previous_price else
                    SwingLabel.EQUAL_HIGH
                )
            else:
                label = (
                    SwingLabel.LOWER_LOW if current_price < previous_price else
                    SwingLabel.HIGHER_LOW if current_price > previous_price else
                    SwingLabel.EQUAL_LOW
                )
        labelled_point = point.model_copy(update={"label": label})
        labelled.append(labelled_point)
        prior.append(labelled_point)
    return labelled


def detect_ll_lh_structures(
    instrument_id: str,
    timeframe_minutes: int,
    swings: Iterable[SwingPoint],
    config: SwingConfig,
) -> list[LLHLEvent]:
    ordered = sorted(swings, key=lambda item: (item.pivot_timestamp, item.kind.value))
    highs = [point for point in ordered if point.kind == SwingKind.HIGH]
    lows = [point for point in ordered if point.kind == SwingKind.LOW]
    lower_highs = [point for point in highs if point.label == SwingLabel.LOWER_HIGH]
    lower_lows = [point for point in lows if point.label == SwingLabel.LOWER_LOW]

    events: list[LLHLEvent] = []
    for lower_high in lower_highs:
        previous_highs = [point for point in highs if point.pivot_timestamp < lower_high.pivot_timestamp]
        if not previous_highs:
            continue
        previous_high = previous_highs[-1]
        prior_lows = [
            point for point in lower_lows
            if previous_high.pivot_timestamp < point.pivot_timestamp < lower_high.pivot_timestamp
        ]
        if not prior_lows:
            continue
        lower_low = prior_lows[-1]
        key = "|".join((
            instrument_id,
            str(timeframe_minutes),
            str(config.left_bars),
            str(config.right_bars),
            previous_high.pivot_timestamp.isoformat(),
            lower_low.pivot_timestamp.isoformat(),
            lower_high.pivot_timestamp.isoformat(),
        ))
        events.append(LLHLEvent(
            event_id=sha256(key.encode("utf-8")).hexdigest(),
            instrument_id=instrument_id,
            timeframe_minutes=timeframe_minutes,
            previous_swing_high_at=previous_high.pivot_timestamp,
            previous_swing_high_price=previous_high.price,
            lower_low_at=lower_low.pivot_timestamp,
            lower_low_price=lower_low.price,
            lower_high_at=lower_high.pivot_timestamp,
            lower_high_price=lower_high.price,
            confirmed_at=max(lower_low.confirmed_at, lower_high.confirmed_at),
        ))
    return events


def analyze_market_structure(
    instrument_id: str,
    timeframe_minutes: int,
    candles: Iterable[Candle],
    config: SwingConfig,
) -> tuple[list[SwingPoint], list[LLHLEvent]]:
    swings = detect_swings(candles, config, timeframe_minutes)
    events = detect_ll_lh_structures(instrument_id, timeframe_minutes, swings, config)
    return swings, events
