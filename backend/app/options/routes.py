from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.db import get_db
from app.options.schemas import (
    ContractSelectionRequest,
    ContractSession,
    ExpiryOption,
    OptionContract,
    SimulatedMasterRequest,
    SimulatedMasterResult,
)
from app.options.service import (
    ContractLockedError,
    ContractSelectionError,
    build_simulated_master,
    contract_to_schema,
    get_nifty_market_expiries,
    get_selected_contract,
    list_contracts,
    select_contract,
    select_contract_quick,
)

router = APIRouter(prefix="/api/v1/options", tags=["options"])


@router.post("/simulated-master", response_model=SimulatedMasterResult)
def create_simulated_master(
    request: SimulatedMasterRequest,
    db: Session = Depends(get_db),
) -> SimulatedMasterResult:
    try:
        snapshot_id, contracts, snapshot, entries = build_simulated_master(db, request)
    except ContractSelectionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return SimulatedMasterResult(
        snapshot_id=snapshot_id,
        contracts=[
            contract_to_schema(entry, contract, snapshot)
            for entry, contract in zip(entries, contracts)
        ],
    )


@router.get("/contracts", response_model=list[OptionContract])
def read_simulated_contracts(
    snapshot_id: Annotated[str, Query(min_length=32, max_length=32)],
    db: Session = Depends(get_db),
) -> list[OptionContract]:
    return [
        contract_to_schema(entry, contract, snapshot)
        for entry, contract, snapshot in list_contracts(db, snapshot_id)
    ]


@router.post("/session/contract", response_model=ContractSession)
def choose_session_contract(
    request: ContractSelectionRequest,
    db: Session = Depends(get_db),
) -> ContractSession:
    try:
        session, entry, contract, snapshot = select_contract(
            db, request.snapshot_id, request.instrument_identifier
        )
    except ContractLockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ContractSelectionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ContractSession(
        session_date=session.session_date,
        snapshot_id=session.snapshot_id,
        contract=contract_to_schema(entry, contract, snapshot),
        algo_locked=session.algo_locked,
        selected_at=session.selected_at,
        locked_at=session.locked_at,
    )


@router.post("/session/select-quick", response_model=ContractSession)
def quick_select_session_contract(
    request: SimulatedMasterRequest,
    db: Session = Depends(get_db),
) -> ContractSession:
    try:
        session, entry, contract, snapshot = select_contract_quick(db, request)
    except ContractLockedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ContractSelectionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ContractSession(
        session_date=session.session_date,
        snapshot_id=session.snapshot_id,
        contract=contract_to_schema(entry, contract, snapshot),
        algo_locked=session.algo_locked,
        selected_at=session.selected_at,
        locked_at=session.locked_at,
    )


@router.get("/session/contract", response_model=ContractSession | None)
def read_session_contract(db: Session = Depends(get_db)) -> ContractSession | None:
    selected = get_selected_contract(db)
    if selected is None:
        return None
    session, entry, contract, snapshot = selected
    return ContractSession(
        session_date=session.session_date,
        snapshot_id=session.snapshot_id,
        contract=contract_to_schema(entry, contract, snapshot),
        algo_locked=session.algo_locked,
        selected_at=session.selected_at,
        locked_at=session.locked_at,
    )


@router.get("/expiries", response_model=list[ExpiryOption])
def read_market_expiries(
    underlying: str = "NIFTY",
    count: int = Query(default=10, ge=1, le=24),
) -> list[dict]:
    """Fetch live market option expiries directly from official Angel One SmartAPI NFO instruments."""
    from app.options.live_market_service import live_option_service
    live_exps = live_option_service.get_live_expiries(count=count)
    if live_exps:
        return [e.model_dump() for e in live_exps]
    return get_nifty_market_expiries(underlying=underlying, count=count)
