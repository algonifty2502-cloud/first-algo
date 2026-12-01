import calendar
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.audit.service import record_event
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.options.models import (
    OptionContractRecord,
    OptionMasterEntryRecord,
    OptionMasterSnapshotRecord,
    SelectedInstrumentRecord,
)
from app.options.schemas import OptionContract, SimulatedMasterRequest

MARKET_TZ = ZoneInfo("Asia/Kolkata")


class ContractSelectionError(ValueError):
    pass


class ContractLockedError(ContractSelectionError):
    pass


def current_session_date() -> date:
    return datetime.now(MARKET_TZ).date()


def _insert_do_nothing(db: Session, model, rows: list[dict], conflict_columns: list[str]):
    dialect = db.bind.dialect.name if db.bind else ""
    if dialect == "postgresql":
        return db.execute(
            pg_insert(model).values(rows).on_conflict_do_nothing(index_elements=conflict_columns)
        )
    if dialect == "sqlite":
        return db.execute(
            sqlite_insert(model).values(rows).on_conflict_do_nothing(index_elements=conflict_columns)
        )
    raise ValueError("Simulated instrument master supports PostgreSQL or SQLite")


def build_simulated_master(
    db: Session, request: SimulatedMasterRequest
) -> tuple[str, list[OptionContractRecord], OptionMasterSnapshotRecord, list[OptionMasterEntryRecord]]:
    today = current_session_date()
    if request.expiry < today:
        raise ContractSelectionError("expiry must not be in the past")
    atm_strike = (request.reference_spot / request.strike_step).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    ) * request.strike_step
    snapshot_id = uuid4().hex
    snapshot = OptionMasterSnapshotRecord(
        snapshot_id=snapshot_id,
        reference_spot=request.reference_spot,
        strike_step=request.strike_step,
        lot_size=request.lot_size,
        expiry=request.expiry,
    )
    db.add(snapshot)
    db.flush()
    contract_rows: list[dict] = []
    entry_rows: list[dict] = []
    opt_type = request.option_type if getattr(request, "option_type", None) in ("CE", "PE") else "CE"
    for offset in (-2, -1, 0, 1, 2):
        strike = atm_strike + request.strike_step * offset
        if strike <= 0:
            continue
        if request.expiry.year > 2050:
            identifier = f"SIM:NIFTY:{request.expiry:%Y%m%d}:{format(strike.normalize(), 'f')}:{opt_type}"
            source = "simulated"
        else:
            from app.options.live_market_service import live_option_service
            real_inst = live_option_service.find_nearest_contract(
                float(strike), request.expiry.strftime("%Y-%m-%d"), opt_type
            )
            if real_inst:
                identifier = real_inst["symbol"]
                source = "angel_one"
            else:
                identifier = f"NIFTY{request.expiry:%d%b%y}{int(strike)}{opt_type}".upper()
                source = "angel_one"

        contract_rows.append({
            "instrument_identifier": identifier,
            "underlying": "NIFTY",
            "segment": "OPTIONS",
            "option_type": opt_type,
            "strike_price": strike,
            "expiry": request.expiry,
            "source": source,
        })
        entry_rows.append({
            "user_id": db.info.get("user_id"),
            "snapshot_id": snapshot_id,
            "instrument_identifier": identifier,
            "is_atm": strike == atm_strike,
        })

    try:
        _insert_do_nothing(db, OptionContractRecord, contract_rows, ["instrument_identifier"])
        _insert_do_nothing(db, OptionMasterEntryRecord, entry_rows, ["user_id", "snapshot_id", "instrument_identifier"])
        db.commit()
    except Exception:
        db.rollback()
        raise

    entries = list(db.scalars(
        select(OptionMasterEntryRecord)
        .where(OptionMasterEntryRecord.snapshot_id == snapshot_id)
        .order_by(OptionMasterEntryRecord.instrument_identifier)
    ))
    contracts = [db.get(OptionContractRecord, entry.instrument_identifier) for entry in entries]
    contracts = [contract for contract in contracts if contract is not None]
    return snapshot_id, contracts, snapshot, entries


def list_contracts(
    db: Session, snapshot_id: str
) -> list[tuple[OptionMasterEntryRecord, OptionContractRecord, OptionMasterSnapshotRecord]]:
    statement = (
        select(OptionMasterEntryRecord, OptionContractRecord, OptionMasterSnapshotRecord)
        .join(OptionContractRecord, OptionContractRecord.instrument_identifier == OptionMasterEntryRecord.instrument_identifier)
        .join(OptionMasterSnapshotRecord, OptionMasterSnapshotRecord.snapshot_id == OptionMasterEntryRecord.snapshot_id)
        .where(OptionMasterEntryRecord.snapshot_id == snapshot_id)
        .order_by(OptionContractRecord.strike_price)
    )
    return list(db.execute(statement).all())


def get_selected_contract(
    db: Session, session_date: date | None = None
) -> tuple[
    SelectedInstrumentRecord,
    OptionMasterEntryRecord,
    OptionContractRecord,
    OptionMasterSnapshotRecord,
] | None:
    session_date = session_date or current_session_date()
    selected = _selected_for_session(db, session_date)
    if selected is None:
        return None
    entry = db.get(
        OptionMasterEntryRecord,
        (selected.snapshot_id, selected.instrument_identifier),
    )
    contract = db.get(OptionContractRecord, selected.instrument_identifier)
    snapshot = db.get(OptionMasterSnapshotRecord, selected.snapshot_id)
    if entry is None or contract is None or snapshot is None:
        return None
    return selected, entry, contract, snapshot


def select_contract(
    db: Session,
    snapshot_id: str,
    instrument_identifier: str,
    session_date: date | None = None,
) -> tuple[
    SelectedInstrumentRecord,
    OptionMasterEntryRecord,
    OptionContractRecord,
    OptionMasterSnapshotRecord,
]:
    session_date = session_date or current_session_date()
    entry = db.get(OptionMasterEntryRecord, (snapshot_id, instrument_identifier))
    contract = db.get(OptionContractRecord, instrument_identifier)
    snapshot = db.get(OptionMasterSnapshotRecord, snapshot_id)
    if entry is None or contract is None or snapshot is None:
        raise ContractSelectionError("contract is not present in the selected simulated master snapshot")
    if contract.underlying != "NIFTY" or contract.segment != "OPTIONS" or contract.option_type not in ("CE", "PE"):
        raise ContractSelectionError("only NIFTY options contracts (CE / PE) are supported")
    if not entry.is_atm:
        raise ContractSelectionError("selected contract must be marked ATM in the chosen snapshot")
    if contract.expiry < session_date:
        raise ContractSelectionError("contract expiry is before the current trading session")

    selected = _selected_for_session(db, session_date)
    if selected and selected.algo_locked:
        raise ContractLockedError("selected contract is locked while the algorithm is running")
    if selected is None:
        selected = SelectedInstrumentRecord(
            session_date=session_date,
            snapshot_id=snapshot_id,
            instrument_identifier=instrument_identifier,
        )
        db.add(selected)
    else:
        selected.snapshot_id = snapshot_id
        selected.instrument_identifier = instrument_identifier
        selected.selected_at = datetime.now(MARKET_TZ)
        selected.unlocked_at = None
    record_event(db, category="options", event="contract_selected",
                 message="User selected the simulated ATM CE contract",
                 instrument_identifier=instrument_identifier,
                 details={"snapshot_id": snapshot_id, "session_date": str(session_date)})
    db.commit()
    db.refresh(selected)
    return selected, entry, contract, snapshot


def set_algo_lock(db: Session, locked: bool, session_date: date | None = None) -> SelectedInstrumentRecord:
    session_date = session_date or current_session_date()
    selected = _selected_for_session(db, session_date)
    if selected is None:
        raise ContractSelectionError("select a valid contract before starting the algorithm")
    selected.algo_locked = locked
    now = datetime.now(MARKET_TZ)
    if locked:
        selected.locked_at = now
        selected.unlocked_at = None
    else:
        selected.unlocked_at = now
    record_event(db, category="automation", event="contract_lock_changed",
                 message="Selected contract session lock changed",
                 instrument_identifier=selected.instrument_identifier,
                 details={"locked": locked, "session_date": str(session_date)})
    db.commit()
    db.refresh(selected)
    return selected


def contract_to_schema(
    entry: OptionMasterEntryRecord,
    contract: OptionContractRecord,
    snapshot: OptionMasterSnapshotRecord,
) -> OptionContract:
    return OptionContract(
        snapshot_id=snapshot.snapshot_id,
        instrument_identifier=contract.instrument_identifier,
        underlying=contract.underlying,
        segment=contract.segment,
        option_type=contract.option_type,
        strike_price=contract.strike_price,
        expiry=contract.expiry,
        lot_size=snapshot.lot_size,
        reference_spot=snapshot.reference_spot,
        is_atm=entry.is_atm,
        source=contract.source,
    )


def _selected_for_session(db: Session, session_date: date) -> SelectedInstrumentRecord | None:
    user_id = db.info.get("user_id")
    statement = select(SelectedInstrumentRecord).where(SelectedInstrumentRecord.session_date == session_date)
    if user_id:
        statement = statement.where(SelectedInstrumentRecord.user_id == user_id)
    else:
        statement = statement.where(SelectedInstrumentRecord.user_id.is_(None))
    return db.scalar(statement)


def get_nifty_market_expiries(underlying: str = "NIFTY", count: int = 10, live_feed: bool = False) -> list[dict[str, Any]]:
    """
    Calculate and return exchange-aligned NSE market expiry dates for NIFTY.
    """
    if live_feed:
        from app.options.live_market_service import live_option_service
        live_exps = live_option_service.get_live_expiries(count=count)
        if live_exps:
            return [e.model_dump() for e in live_exps]

    today = current_session_date()
    expiries: list[dict[str, Any]] = []

    # Find the first upcoming Thursday (weekday 3 in Python: Monday=0, Sunday=6)
    days_ahead = (3 - today.weekday() + 7) % 7
    first_thursday = today if days_ahead == 0 else today + timedelta(days=days_ahead)

    curr_thu = first_thursday
    while len(expiries) < count:
        _, last_day_num = calendar.monthrange(curr_thu.year, curr_thu.month)
        last_day_of_month = date(curr_thu.year, curr_thu.month, last_day_num)
        days_to_month_end = (last_day_of_month - curr_thu).days
        is_monthly = days_to_month_end < 7

        days_left = (curr_thu - today).days
        is_current = len(expiries) == 0

        expiries.append({
            "date": curr_thu,
            "display": curr_thu.strftime("%d %b %Y"),
            "label": f"{curr_thu.strftime('%d %b %Y')} ({'Monthly' if is_monthly else 'Weekly'})",
            "type": "MONTHLY" if is_monthly else "WEEKLY",
            "days_to_expiry": max(0, days_left),
            "is_current": is_current,
            "underlying": underlying,
        })
        curr_thu += timedelta(days=7)

    return expiries
