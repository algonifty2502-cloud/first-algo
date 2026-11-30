from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import Base
from app.options.models import OptionContractRecord
from app.options.schemas import SimulatedMasterRequest
from app.options.service import (
    ContractLockedError,
    ContractSelectionError,
    build_simulated_master,
    get_selected_contract,
    select_contract,
    set_algo_lock,
)


def test_instrument_master_generates_candidates_without_selecting_one() -> None:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            snapshot_id, contracts, snapshot, entries = build_simulated_master(
                session,
                SimulatedMasterRequest(
                    reference_spot=Decimal("24123"),
                    strike_step=Decimal("50"),
                    lot_size=60,
                    expiry=date(2099, 1, 29),
                ),
            )
            selected = get_selected_contract(session)
            stored_snapshot_id = snapshot.snapshot_id
    finally:
        engine.dispose()

    assert len(contracts) == 5
    assert len(entries) == 5
    assert sum(entry.is_atm for entry in entries) == 1
    assert all(contract.underlying == "NIFTY" for contract in contracts)
    assert all(contract.option_type == "CE" for contract in contracts)
    assert all(contract.source == "simulated" for contract in contracts)
    assert stored_snapshot_id == snapshot_id
    assert selected is None


def test_manual_selection_and_session_lock_prevent_switching() -> None:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    session_date = date(2025, 1, 3)
    try:
        with Session(engine) as session:
            first_snapshot_id, first_master, _first_snapshot, first_entries = build_simulated_master(
                session,
                SimulatedMasterRequest(
                    reference_spot=Decimal("24000"),
                    strike_step=Decimal("50"),
                    lot_size=60,
                    expiry=date(2099, 1, 29),
                ),
            )
            first_atm_entry = next(item for item in first_entries if item.is_atm)
            first_contract = session.get(OptionContractRecord, first_atm_entry.instrument_identifier)
            selected, _entry, contract, _snapshot = select_contract(
                session, first_snapshot_id, first_atm_entry.instrument_identifier, session_date
            )
            first_is_atm = _entry.is_atm
            selected_unlocked = selected.algo_locked
            set_algo_lock(session, True, session_date)
            second_snapshot_id, _second_master, _second_snapshot, second_entries = build_simulated_master(
                session,
                SimulatedMasterRequest(
                    reference_spot=Decimal("24100"),
                    strike_step=Decimal("50"),
                    lot_size=60,
                    expiry=date(2099, 1, 29),
                ),
            )
            second_atm_entry = next(item for item in second_entries if item.is_atm)
            with pytest.raises(ContractLockedError):
                select_contract(session, second_snapshot_id, second_atm_entry.instrument_identifier, session_date)
            set_algo_lock(session, False, session_date)
            replacement, _replacement_entry, replacement_contract, _replacement_snapshot = select_contract(
                session, second_snapshot_id, second_atm_entry.instrument_identifier, session_date
            )
            replacement_unlocked = replacement.algo_locked
            replacement_identifier = replacement_contract.instrument_identifier
            original_identifier = first_contract.instrument_identifier
    finally:
        engine.dispose()

    assert first_is_atm is True
    assert selected_unlocked is False
    assert replacement_unlocked is False
    assert replacement_identifier != original_identifier


def test_selection_rejects_non_atm_and_unknown_contracts() -> None:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            snapshot_id, contracts, _snapshot, entries = build_simulated_master(
                session,
                SimulatedMasterRequest(
                    reference_spot=Decimal("24000"),
                    strike_step=Decimal("50"),
                    lot_size=60,
                    expiry=date(2099, 1, 29),
                ),
            )
            non_atm = next(item for item in entries if not item.is_atm)
            with pytest.raises(ContractSelectionError, match="ATM"):
                select_contract(session, snapshot_id, non_atm.instrument_identifier)
            with pytest.raises(ContractSelectionError, match="not present"):
                select_contract(session, snapshot_id, "NOT-IN-MASTER")
    finally:
        engine.dispose()


def test_get_nifty_market_expiries() -> None:
    from app.options.service import get_nifty_market_expiries
    expiries = get_nifty_market_expiries(underlying="NIFTY", count=8)
    assert len(expiries) == 8
    # All must be Thursdays (weekday() == 3)
    for exp in expiries:
        assert exp["date"].weekday() == 3
        assert exp["underlying"] == "NIFTY"
        assert exp["type"] in ("WEEKLY", "MONTHLY")
        assert exp["days_to_expiry"] >= 0
    assert expiries[0]["is_current"] is True


def test_simulated_master_generates_pe_contracts() -> None:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            snapshot_id, contracts, snapshot, entries = build_simulated_master(
                session,
                SimulatedMasterRequest(
                    reference_spot=Decimal("24500"),
                    strike_step=Decimal("50"),
                    lot_size=65,
                    expiry=date(2099, 1, 29),
                    option_type="PE",
                ),
            )
            assert len(contracts) == 5
            assert all(c.option_type == "PE" for c in contracts)
            assert all(c.instrument_identifier.endswith(":PE") for c in contracts)
    finally:
        engine.dispose()

