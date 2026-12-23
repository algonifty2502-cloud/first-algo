from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.strategy.models import StrategySetupRecord
from app.strategy.three_candle_engine import (
    CandleData,
    ThreeCandleSetup,
    ThreeCandleState,
    ThreeCandleStrategyEngine,
)

logger = logging.getLogger(__name__)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _text_limit(column: str) -> int:
    return getattr(StrategySetupRecord.__table__.c[column].type, "length", None) or 255


def persist_strategy_setup(db: Session, setup: ThreeCandleSetup) -> StrategySetupRecord:
    """Persist current state of 3-candle strategy setup to database."""
    uid = db.info.get("user_id") or getattr(setup, "user_id", None)
    stmt = select(StrategySetupRecord).where(StrategySetupRecord.setup_id == setup.setup_id)
    if uid:
        stmt = stmt.where(StrategySetupRecord.user_id == uid)
    else:
        stmt = stmt.where(StrategySetupRecord.user_id.is_(None))
    record = db.scalar(stmt)

    if record is None:
        record = StrategySetupRecord(
            user_id=uid,
            setup_id=setup.setup_id,
            instrument_id=setup.instrument_id,
            timeframe_minutes=setup.timeframe_minutes,
            state=setup.state.value,
            status_message=setup.status_message,
        )
        db.add(record)

    record.state = setup.state.value
    # A long broker error text must never make the save itself fail (Postgres refuses it).
    record.status_message = (setup.status_message or "")[:_text_limit("status_message")]
    record.invalidation_reason = (
        setup.invalidation_reason[:_text_limit("invalidation_reason")] if setup.invalidation_reason else setup.invalidation_reason)

    # C1
    if setup.c1:
        record.c1_open = setup.c1.open
        record.c1_high = setup.c1.high
        record.c1_low = setup.c1.low
        record.c1_close = setup.c1.close
        record.c1_timestamp = setup.c1.timestamp
        record.c1_volume = setup.c1.volume

    # C2
    if setup.c2:
        record.c2_open = setup.c2.open
        record.c2_high = setup.c2.high
        record.c2_low = setup.c2.low
        record.c2_close = setup.c2.close
        record.c2_timestamp = setup.c2.timestamp
        record.c2_volume = setup.c2.volume
    record.c2_low_broken = setup.c2_low_broken
    record.c2_high_breached = setup.c2_high_breached

    # C3 / Levels
    record.entry_trigger_level = setup.entry_trigger_level
    record.stop_loss_level = setup.stop_loss_level
    record.c2_range = setup.c2_range
    record.target_points = setup.target_points
    record.target_level = setup.target_level
    record.c3_timestamp = setup.c3_timestamp
    record.c3_breakout_triggered = setup.c3_breakout_triggered

    # Options Execution
    record.selected_contract_id = setup.selected_contract_id
    record.option_entry_avg_price = setup.option_entry_avg_price
    record.option_live_premium = setup.option_live_premium
    record.option_exit_avg_price = setup.option_exit_avg_price
    record.order_id = setup.order_id
    record.exit_order_id = setup.exit_order_id

    try:
        db.commit()
        db.refresh(record)
    except Exception as exc:
        db.rollback()
        logger.error("Failed to persist strategy setup: %s", exc)
        raise

    return record


def setup_from_record(record: StrategySetupRecord) -> ThreeCandleSetup:
    """Rebuild a setup (candles, levels, contract, order ids) from its database row."""
    c1 = None
    if record.c1_open is not None and record.c1_timestamp is not None:
        c1 = CandleData(
            open=record.c1_open,
            high=record.c1_high,
            low=record.c1_low,
            close=record.c1_close,
            timestamp=_as_utc(record.c1_timestamp),
            volume=record.c1_volume or 0,
        )

    c2 = None
    if record.c2_open is not None and record.c2_timestamp is not None:
        c2 = CandleData(
            open=record.c2_open,
            high=record.c2_high,
            low=record.c2_low,
            close=record.c2_close,
            timestamp=_as_utc(record.c2_timestamp),
            volume=record.c2_volume or 0,
        )

    recovered_state = ThreeCandleState(record.state)
    active_position_states = {
        ThreeCandleState.POSITION_OPEN,
        ThreeCandleState.STOP_LOSS_TRIGGERED,
        ThreeCandleState.TARGET_TRIGGERED,
        ThreeCandleState.OTHER_EXIT,
        ThreeCandleState.EXIT_ORDER_PENDING,
    }
    return ThreeCandleSetup(
        user_id=record.user_id,
        setup_id=record.setup_id,
        instrument_id=record.instrument_id,
        timeframe_minutes=record.timeframe_minutes,
        state=recovered_state,
        status_message=record.status_message,
        c1=c1,
        c2=c2,
        c2_low_broken=record.c2_low_broken,
        c2_high_breached=record.c2_high_breached,
        entry_trigger_level=record.entry_trigger_level,
        stop_loss_level=record.stop_loss_level,
        c2_range=record.c2_range,
        target_points=record.target_points,
        target_level=record.target_level,
        c3_timestamp=_as_utc(record.c3_timestamp),
        c3_breakout_triggered=record.c3_breakout_triggered,
        selected_contract_id=record.selected_contract_id,
        option_entry_avg_price=record.option_entry_avg_price,
        option_live_premium=record.option_live_premium,
        option_exit_avg_price=record.option_exit_avg_price,
        order_id=record.order_id,
        exit_order_id=record.exit_order_id,
        invalidation_reason=record.invalidation_reason,
        has_active_position=(recovered_state in active_position_states),
    )


def recover_active_strategy_engine(db: Session, instrument_id: str = "NIFTY") -> ThreeCandleStrategyEngine:
    """
    Recover the last active strategy setup on backend restart.
    Prevents duplicate entries or tick history amnesia.
    """
    engine = ThreeCandleStrategyEngine(instrument_id=instrument_id)
    record = db.scalar(
        select(StrategySetupRecord)
        .where(
            StrategySetupRecord.instrument_id == instrument_id,
            StrategySetupRecord.state.notin_([
                ThreeCandleState.POSITION_CLOSED.value,
                ThreeCandleState.INVALIDATED.value,
                ThreeCandleState.EXPIRED.value,
            ]),
        )
        .order_by(StrategySetupRecord.created_at.desc())
        .limit(1)
    )

    if record:
        engine.setup = setup_from_record(record)
        logger.info("Recovered strategy setup %s in state %s", record.setup_id, engine.setup.state)

    return engine
