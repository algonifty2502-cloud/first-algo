from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.market_data.schemas import Candle
from app.strategy.engine import SwingKind, SwingLabel, SwingPoint
from app.strategy.entry_engine import (
    EntrySetup,
    SetupState,
    VolumeRule,
    apply_confirmed_swings,
    process_completed_candle,
    reset_setup,
)


T0 = datetime(2025, 1, 3, 3, 45, tzinfo=timezone.utc)


def swing(kind, label, index, price):
    return SwingPoint(
        kind=kind,
        label=label,
        candle_index=index,
        pivot_timestamp=T0 + timedelta(minutes=5 * index),
        confirmed_at=T0 + timedelta(minutes=5 * index + 15),
        price=str(price),
    )


def ready_setup():
    setup = EntrySetup(instrument_identifier="NIFTY-CE-TEST")
    points = [
        swing(SwingKind.LOW, SwingLabel.LOWER_LOW, 1, 100),
        swing(SwingKind.HIGH, SwingLabel.LOWER_HIGH, 3, 110),
        swing(SwingKind.LOW, SwingLabel.LOWER_LOW, 5, 95),
    ]
    result = apply_confirmed_swings(setup, points)
    assert result.state == SetupState.WAITING_FOR_BREAKOUT
    return result


def candle(at, *, opening="111", high="114", low="110", close="113", volume=101):
    return Candle(timestamp=at, open=opening, high=high, low=low, close=close, volume=volume)


def prior_bars(volumes=(100, 100, 100, 100, 100)):
    base = T0 + timedelta(minutes=70)
    return [candle(base + timedelta(minutes=5 * index), opening="105", high="106", low="104", close="105", volume=vol)
            for index, vol in enumerate(volumes)]


def breakout_bar(volume=101, **kwargs):
    # Its close time is later than the second-LL confirmation.
    return candle(T0 + timedelta(minutes=95), volume=volume, **kwargs)


def test_valid_ll_lh_ll_sequence_emits_idempotent_buy_ce_signal():
    result = process_completed_candle(ready_setup(), breakout_bar(), prior_bars(), VolumeRule(),
                                      timeframe_minutes=5, is_complete=True)
    assert result.setup.state == SetupState.BREAKOUT_CONFIRMED
    assert result.signal is not None and result.signal.side == "BUY_CE"
    assert result.signal.average_previous_volume == Decimal("100")
    again = process_completed_candle(result.setup, breakout_bar(), prior_bars(), VolumeRule(),
                                     timeframe_minutes=5, is_complete=True)
    assert again.signal is None


@pytest.mark.parametrize("kind,label,price,expected", [
    (SwingKind.HIGH, SwingLabel.LOWER_HIGH, 110, SetupState.WAITING_FOR_FIRST_LL),
    (SwingKind.LOW, SwingLabel.HIGHER_LOW, 99, SetupState.WAITING_FOR_FIRST_LL),
])
def test_first_pivot_must_be_confirmed_lower_low(kind, label, price, expected):
    assert apply_confirmed_swings(EntrySetup(instrument_identifier="X"), [swing(kind, label, 1, price)]).state == expected


def test_swing_sequence_requires_later_lh_and_strictly_lower_second_low():
    base = EntrySetup(instrument_identifier="X")
    invalid_lh = swing(SwingKind.HIGH, SwingLabel.LOWER_HIGH, 1, 110)
    assert apply_confirmed_swings(base, [invalid_lh]).state == SetupState.WAITING_FOR_FIRST_LL
    equal_second = [swing(SwingKind.LOW, SwingLabel.LOWER_LOW, 1, 100),
                    swing(SwingKind.HIGH, SwingLabel.LOWER_HIGH, 3, 110),
                    swing(SwingKind.LOW, SwingLabel.LOWER_LOW, 5, 100)]
    assert apply_confirmed_swings(base, equal_second).state == SetupState.SETUP_INVALIDATED


def test_breakout_requires_completed_five_minute_green_close_above_lh():
    setup = ready_setup()
    for kwargs in ({"close": "110"}, {"opening": "113", "close": "112"}):
        result = process_completed_candle(setup, breakout_bar(**kwargs), prior_bars(), VolumeRule(),
                                          timeframe_minutes=5, is_complete=True)
        assert result.signal is None
    incomplete = process_completed_candle(setup, breakout_bar(), prior_bars(), VolumeRule(),
                                          timeframe_minutes=5, is_complete=False)
    assert incomplete.setup == setup and incomplete.signal is None


def test_non_five_minute_is_rejected():
    with pytest.raises(ValueError, match="only 5-minute"):
        process_completed_candle(ready_setup(), breakout_bar(), prior_bars(), VolumeRule(),
                                 timeframe_minutes=1, is_complete=True)


@pytest.mark.parametrize("volume,prior,expected", [
    (100, (100, 100, 100, 100, 100), SetupState.SETUP_INVALIDATED),  # Equality fails.
    (101, (100, 100, 100, 100), SetupState.SETUP_INVALIDATED),       # Too few bars.
    (101, (100, 100, 0, 100, 100), SetupState.SETUP_INVALIDATED),    # Zero prior volume.
    (0, (100, 100, 100, 100, 100), SetupState.SETUP_INVALIDATED),    # Zero breakout volume.
    (105, (100, 100, 100, 100, 100), SetupState.BREAKOUT_CONFIRMED),
])
def test_volume_strictly_exceeds_average_of_five_prior_bars(volume, prior, expected):
    result = process_completed_candle(ready_setup(), breakout_bar(volume), prior_bars(prior), VolumeRule(),
                                      timeframe_minutes=5, is_complete=True)
    assert result.setup.state == expected
    assert (result.signal is not None) == (expected == SetupState.BREAKOUT_CONFIRMED)


def test_volume_multiplier_is_configurable_and_invalid_setup_resets():
    assert VolumeRule(multiplier=Decimal("1.1")).multiplier == Decimal("1.1")
    strict = process_completed_candle(ready_setup(), breakout_bar(105), prior_bars(),
                                     VolumeRule(multiplier=Decimal("1.1")),
                                     timeframe_minutes=5, is_complete=True)
    assert strict.setup.state == SetupState.SETUP_INVALIDATED
    assert strict.signal is None
    setup = ready_setup().model_copy(update={"state": SetupState.SETUP_INVALIDATED})
    assert reset_setup(setup).state == SetupState.WAITING_FOR_FIRST_LL


def test_volume_window_must_be_consecutive_completed_five_minute_bars():
    bars = prior_bars()
    bars[2] = bars[2].model_copy(update={"timestamp": bars[2].timestamp + timedelta(minutes=2)})
    result = process_completed_candle(ready_setup(), breakout_bar(), bars, VolumeRule(),
                                      timeframe_minutes=5, is_complete=True)
    assert result.signal is None
    assert result.setup.state == SetupState.SETUP_INVALIDATED


def test_generated_signal_contains_all_setup_references():
    result = process_completed_candle(ready_setup(), breakout_bar(), prior_bars(), VolumeRule(),
                                      timeframe_minutes=5, is_complete=True)
    signal = result.signal
    assert signal is not None
    assert signal.first_ll_price == Decimal("100") and signal.lh_price == Decimal("110")
    assert signal.second_ll_price == Decimal("95")
    assert signal.breakout_close == Decimal("113") and signal.breakout_volume == 101

