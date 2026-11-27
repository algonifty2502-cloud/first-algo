from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.db import get_db
from app.strategy.engine import LLHLEvent
from app.strategy.service import read_structure_events
from app.strategy.entry_engine import VolumeRule

router = APIRouter(prefix="/api/v1/strategy", tags=["strategy"])


@router.get("/patterns", response_model=list[LLHLEvent])
def pattern_history(
    instrument_id: Annotated[str, Query(min_length=1, max_length=100)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    db: Session = Depends(get_db),
) -> list[LLHLEvent]:
    """Read previously detected structures. This endpoint never starts a scan."""
    return read_structure_events(db, instrument_id, limit)


@router.get("/automation/status")
def automation_status() -> dict:
    """Show the Phase 9 readiness gates without treating imported/simulated data as live."""
    return {
        "automation": "stopped",
        "setup_state": "WAITING_FOR_FIRST_LL",
        "entry_mapping": "LL → LH → LL → completed bullish 5-minute close above LH",
        "entry_mapping_approved": True,
        "volume_rule": {
            "lookback_completed_candles": VolumeRule().lookback,
            "multiplier": str(VolumeRule().multiplier),
            "comparison": "strictly_greater_than",
            "approval": "confirmed",
        },
        "data_source": "live",
        "live_data_connected": False,
        "selected_contract_locked": False,
        "start_enabled": False,
        "reason": "LIVE DATA NOT CONNECTED. Connect a supported live market data provider before starting automation.",
        "execution_mode": "paper_only",
        "live_order_execution": False,
    }


@router.post("/automation/start")
def start_automation() -> dict:
    """Fail closed until a real live feed adapter is connected and verified."""
    raise HTTPException(
        status_code=409,
        detail="LIVE DATA NOT CONNECTED. Automation cannot start from imported or simulated candles.",
    )
