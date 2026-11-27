from datetime import timezone
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.audit.service import record_event
from app.strategy.config import SwingConfig
from app.strategy.engine import LLHLEvent
from app.strategy.models import DetectedPatternRecord, TradingSignalRecord


def persist_structure_events(db: Session, events: Iterable[LLHLEvent], config: SwingConfig) -> int:
    event_list = list(events)
    if not event_list:
        return 0

    pattern_rows = [
        {
            "user_id": db.info.get("user_id"),
            "event_id": event.event_id,
            "instrument_id": event.instrument_id,
            "timeframe_minutes": event.timeframe_minutes,
            "left_bars": config.left_bars,
            "right_bars": config.right_bars,
            "previous_swing_high_at": event.previous_swing_high_at,
            "previous_swing_high_price": event.previous_swing_high_price,
            "lower_low_at": event.lower_low_at,
            "lower_low_price": event.lower_low_price,
            "lower_high_at": event.lower_high_at,
            "lower_high_price": event.lower_high_price,
            "confirmed_at": event.confirmed_at,
            "event_type": event.event_type,
        }
        for event in event_list
    ]
    signal_rows = [
        {
            "user_id": db.info.get("user_id"),
            "event_id": event.event_id,
            "signal_type": event.event_type,
            "execution_side": None,
            "executable": False,
            "mapping_state": "disabled_pending_confirmation",
        }
        for event in event_list
    ]

    dialect = db.bind.dialect.name if db.bind else ""
    if dialect not in {"postgresql", "sqlite"}:
        raise ValueError("Strategy event persistence supports PostgreSQL or SQLite")

    if db.info.get("user_id") is None:
        existing_ids = set(db.scalars(select(DetectedPatternRecord.event_id).where(
            DetectedPatternRecord.user_id.is_(None),
            DetectedPatternRecord.event_id.in_([event.event_id for event in event_list]),
        )))
        pattern_rows = [row for row in pattern_rows if row["event_id"] not in existing_ids]
        signal_rows = [row for row in signal_rows if row["event_id"] not in existing_ids]
        if not pattern_rows:
            return 0

    def insert_ignoring_duplicate(model, rows, constraint: str):
        if dialect == "postgresql":
            return pg_insert(model).values(rows).on_conflict_do_nothing(constraint=constraint)
        return sqlite_insert(model).values(rows).on_conflict_do_nothing(index_elements=["user_id", "event_id"])

    try:
        inserted = db.execute(
            insert_ignoring_duplicate(
                DetectedPatternRecord, pattern_rows, "uq_detected_pattern_event_id"
            )
        ).rowcount or 0
        db.execute(
            insert_ignoring_duplicate(
                TradingSignalRecord, signal_rows, "uq_trading_signal_event_id"
            )
        )
        record_event(db, category="strategy", event="patterns_persisted",
                     message="Confirmed LL-LH structure events persisted as non-executable signals",
                     details={"event_count": inserted, "instrument_identifier": event_list[0].instrument_id,
                              "timeframe_minutes": event_list[0].timeframe_minutes})
        db.commit()
    except Exception:
        db.rollback()
        raise
    return inserted


def read_structure_events(db: Session, instrument_id: str, limit: int = 500) -> list[LLHLEvent]:
    statement = (
        select(DetectedPatternRecord)
        .where(DetectedPatternRecord.instrument_id == instrument_id)
        .order_by(DetectedPatternRecord.confirmed_at.desc())
        .limit(limit)
    )
    result: list[LLHLEvent] = []
    for record in db.scalars(statement):
        def as_utc(timestamp):
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                return timestamp.replace(tzinfo=timezone.utc)
            return timestamp

        result.append(LLHLEvent(
            event_id=record.event_id,
            instrument_id=record.instrument_id,
            timeframe_minutes=record.timeframe_minutes,
            previous_swing_high_at=as_utc(record.previous_swing_high_at),
            previous_swing_high_price=str(record.previous_swing_high_price),
            lower_low_at=as_utc(record.lower_low_at),
            lower_low_price=str(record.lower_low_price),
            lower_high_at=as_utc(record.lower_high_at),
            lower_high_price=str(record.lower_high_price),
            confirmed_at=as_utc(record.confirmed_at),
        ))
    return result
