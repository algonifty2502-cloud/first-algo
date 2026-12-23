import csv
import io
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Iterable, Literal
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.market_calendar import is_trading_day
from app.market_data.models import CandleRecord
from app.market_data.schemas import Candle

MARKET_TZ = ZoneInfo("Asia/Kolkata")
MAX_CSV_BYTES = 20 * 1024 * 1024
MAX_MISSING_REPORT = 1000
DB_INSERT_BATCH_SIZE = 500
ALLOWED_COLUMNS = {"timestamp", "open", "high", "low", "close", "volume"}


class CandleImportError(ValueError):
    pass


def parse_candle_csv(csv_text: str) -> list[Candle]:
    if len(csv_text.encode("utf-8")) > MAX_CSV_BYTES:
        raise CandleImportError("CSV exceeds the 20 MiB import limit")
    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        raise CandleImportError("CSV must include a header row")
    columns = {name.strip() for name in reader.fieldnames if name}
    missing_columns = ALLOWED_COLUMNS - columns
    if missing_columns:
        raise CandleImportError(f"CSV is missing columns: {', '.join(sorted(missing_columns))}")

    candles: list[Candle] = []
    seen: set[datetime] = set()
    for row_number, row in enumerate(reader, start=2):
        try:
            normalized = {key.strip(): value for key, value in row.items() if key}
            candle = Candle.model_validate(normalized).as_utc()
        except (ValidationError, ValueError, TypeError) as exc:
            raise CandleImportError(f"Invalid candle on CSV row {row_number}: {exc}") from exc
        if candle.timestamp in seen:
            raise CandleImportError(f"Duplicate timestamp on CSV row {row_number}")
        seen.add(candle.timestamp)
        candles.append(candle)

    if not candles:
        raise CandleImportError("CSV contains no candle rows")
    candles.sort(key=lambda candle: candle.timestamp)
    return candles


def aggregate_candles(candles: Iterable[Candle], timeframe_minutes: Literal[1, 5, 15]) -> list[Candle]:
    ordered = sorted((candle.as_utc() for candle in candles), key=lambda candle: candle.timestamp)
    if timeframe_minutes == 1:
        return ordered

    groups: dict[datetime, list[Candle]] = {}
    for candle in ordered:
        local_time = candle.timestamp.astimezone(MARKET_TZ)
        market_open = datetime.combine(local_time.date(), time(9, 15), tzinfo=MARKET_TZ)
        elapsed_minutes = int((local_time - market_open).total_seconds() // 60)
        bucket_local = market_open + timedelta(
            minutes=(elapsed_minutes // timeframe_minutes) * timeframe_minutes
        )
        bucket_utc = bucket_local.astimezone(timezone.utc)
        groups.setdefault(bucket_utc, []).append(candle)

    result: list[Candle] = []
    for timestamp, group in sorted(groups.items()):
        group.sort(key=lambda candle: candle.timestamp)
        result.append(Candle(
            timestamp=timestamp,
            open=group[0].open,
            high=max(item.high for item in group),
            low=min(item.low for item in group),
            close=group[-1].close,
            volume=sum(item.volume for item in group),
        ))
    return result


def validate_candle_timeframe(
    candles: Iterable[Candle], timeframe_minutes: Literal[1, 5, 15]
) -> None:
    """Validate imported candles use session-start timestamps for their bar opens."""
    for candle in candles:
        local = candle.timestamp.astimezone(MARKET_TZ)
        market_open = datetime.combine(local.date(), time(9, 15), tzinfo=MARKET_TZ)
        elapsed = int((local - market_open).total_seconds() // 60)
        if local.second or local.microsecond or elapsed < 0 or elapsed >= 375 or elapsed % timeframe_minutes:
            raise CandleImportError(
                f"Candle timestamp {local.isoformat()} is not aligned to a {timeframe_minutes}-minute "
                "bar opening time in the 09:15–15:30 IST session"
            )


def detect_missing_candles(
    candles: Iterable[Candle], timeframe_minutes: Literal[1, 5, 15]
) -> tuple[list[datetime], bool]:
    ordered = sorted((item.as_utc() for item in candles), key=lambda item: item.timestamp)
    missing: list[datetime] = []
    truncated = False
    interval = timedelta(minutes=timeframe_minutes)
    for previous, following in zip(ordered, ordered[1:]):
        if previous.timestamp.astimezone(MARKET_TZ).date() != following.timestamp.astimezone(MARKET_TZ).date():
            continue
        current = previous.timestamp + interval
        end = following.timestamp
        while current < end:
            local = current.astimezone(MARKET_TZ)
            if (
                is_trading_day(local.date())
                and local.time() >= time(9, 15)
                and local.time() < time(15, 30)
                and local.date() == end.astimezone(MARKET_TZ).date()
            ):
                if len(missing) == MAX_MISSING_REPORT:
                    truncated = True
                    return missing, truncated
                missing.append(current)
            current += interval
    return missing, truncated


def persist_candles(
    db: Session,
    instrument_id: str,
    candles: Iterable[Candle],
    timeframe_minutes: Literal[1, 5, 15],
    source: Literal["historical", "simulated"],
) -> int:
    rows = [
        {
            "user_id": db.info.get("user_id"),
            "instrument_id": instrument_id,
            "timestamp": candle.timestamp.astimezone(timezone.utc),
            "timeframe_minutes": timeframe_minutes,
            "open": candle.open,
            "high": candle.high,
            "low": candle.low,
            "close": candle.close,
            "volume": candle.volume,
            "source": source,
        }
        for candle in candles
    ]
    if not rows:
        return 0

    # Metadata-created unit-test databases permit null owners, unlike the migrated
    # application schema. Preserve duplicate semantics for that internal case.
    if db.info.get("user_id") is None:
        existing = {timestamp.replace(tzinfo=timezone.utc) if timestamp.tzinfo is None else timestamp.astimezone(timezone.utc)
                    for timestamp in db.scalars(select(CandleRecord.timestamp).where(
            CandleRecord.user_id.is_(None),
            CandleRecord.instrument_id == instrument_id,
            CandleRecord.timeframe_minutes == timeframe_minutes,
            CandleRecord.timestamp.in_([row["timestamp"] for row in rows]),
        ))}
        seen = set(existing)
        unique_rows = []
        for row in rows:
            if row["timestamp"] not in seen:
                seen.add(row["timestamp"])
                unique_rows.append(row)
        rows = unique_rows
        if not rows:
            return 0

    dialect = db.bind.dialect.name if db.bind else ""
    if dialect == "postgresql":
        def build_statement(batch):
            return pg_insert(CandleRecord).values(batch).on_conflict_do_nothing(
                constraint="uq_market_candle_key"
            )
    elif dialect == "sqlite":
        def build_statement(batch):
            return sqlite_insert(CandleRecord).values(batch).on_conflict_do_nothing(
                index_elements=["user_id", "instrument_id", "timeframe_minutes", "timestamp"]
            )
    else:
        existing = set(db.scalars(select(CandleRecord.timestamp).where(
            CandleRecord.instrument_id == instrument_id,
            CandleRecord.timeframe_minutes == timeframe_minutes,
            CandleRecord.timestamp.in_([row["timestamp"] for row in rows]),
        )))
        rows = [row for row in rows if row["timestamp"] not in existing]
        if not rows:
            return 0
        def build_statement(batch):
            return CandleRecord.__table__.insert().values(batch)

    try:
        inserted = 0
        for offset in range(0, len(rows), DB_INSERT_BATCH_SIZE):
            batch = rows[offset: offset + DB_INSERT_BATCH_SIZE]
            inserted += db.execute(build_statement(batch)).rowcount or 0
        db.commit()
    except Exception:
        db.rollback()
        raise
    return inserted


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_candles(
    db: Session,
    instrument_id: str,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 5000,
    timeframe_minutes: Literal[1, 5, 15] = 5,
) -> list[CandleRecord]:
    direct_statement = select(CandleRecord).where(
        CandleRecord.instrument_id == instrument_id,
        CandleRecord.timeframe_minutes == timeframe_minutes,
    )
    if start:
        direct_statement = direct_statement.where(CandleRecord.timestamp >= _as_utc(start))
    if end:
        direct_statement = direct_statement.where(CandleRecord.timestamp < _as_utc(end))
    direct = list(db.scalars(direct_statement.order_by(CandleRecord.timestamp).limit(limit)))
    if direct or timeframe_minutes == 1:
        return direct

    statement = select(CandleRecord).where(
        CandleRecord.instrument_id == instrument_id,
        CandleRecord.timeframe_minutes == 1,
    )
    if start:
        statement = statement.where(CandleRecord.timestamp >= _as_utc(start))
    if end:
        statement = statement.where(CandleRecord.timestamp < _as_utc(end))
    return list(db.scalars(statement.order_by(CandleRecord.timestamp).limit(limit)))


def record_to_candle(record: CandleRecord) -> Candle:
    timestamp = record.timestamp
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return Candle(
        timestamp=timestamp,
        open=Decimal(record.open),
        high=Decimal(record.high),
        low=Decimal(record.low),
        close=Decimal(record.close),
        volume=record.volume,
    )
