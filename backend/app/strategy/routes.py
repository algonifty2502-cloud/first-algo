from datetime import datetime
from decimal import Decimal
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import get_db
from app.strategy.engine import LLHLEvent
from app.strategy.entry_engine import VolumeRule
from app.strategy.service import read_structure_events
from app.strategy.three_candle_engine import (
    CandleData,
    ThreeCandleState,
    ThreeCandleStrategyEngine,
)
from app.strategy.three_candle_service import (
    persist_strategy_setup,
    recover_active_strategy_engine,
)

router = APIRouter(prefix="/api/v1/strategy", tags=["strategy"])

# Global singleton engine instance for runtime state management
three_candle_engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
three_candle_engine.set_data_feed_status(False)


class TickInput(BaseModel):
    price: Decimal = Field(gt=0)
    timestamp: Optional[datetime] = None
    is_option_tick: bool = False


class CandleInput(BaseModel):
    open: Decimal = Field(gt=0)
    high: Decimal = Field(gt=0)
    low: Decimal = Field(gt=0)
    close: Decimal = Field(gt=0)
    timestamp: datetime
    volume: int = Field(default=0, ge=0)


@router.get("/patterns", response_model=list[LLHLEvent])
def pattern_history(
    instrument_id: Annotated[str, Query(min_length=1, max_length=100)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    db: Session = Depends(get_db),
) -> list[LLHLEvent]:
    """Read previously detected structures. This endpoint never starts a scan."""
    return read_structure_events(db, instrument_id, limit)


@router.get("/three-candle/status")
def three_candle_status(db: Session = Depends(get_db)) -> dict:
    """Return comprehensive 3-candle strategy state and dashboard summary."""
    summary = three_candle_engine.get_dashboard_summary()
    summary["strategy_rules"] = {
        "timeframe": "5-minute exclusively",
        "candle_1": "Must be bearish (C1_CLOSE < C1_OPEN). Sets reference HIGH and LOW.",
        "candle_2": "Must break C1_LOW, close GREEN, and NEVER exceed C1_HIGH at any point.",
        "candle_3": "Intrabar breakout when live price strictly crosses above C2_HIGH.",
        "stop_loss": "Strictly C2_LOW (low of setup green candle). No percentage SL.",
    }
    return summary


@router.post("/three-candle/tick")
def process_live_tick(body: TickInput, db: Session = Depends(get_db)) -> dict:
    """Process a live intrabar tick against the 3-candle state machine."""
    ts = body.timestamp or datetime.now()
    setup = three_candle_engine.process_tick(body.price, ts, is_option_tick=body.is_option_tick)
    persist_strategy_setup(db, setup)
    return three_candle_engine.get_dashboard_summary()


@router.post("/three-candle/candle")
def process_completed_candle(body: CandleInput, db: Session = Depends(get_db)) -> dict:
    """Process a completed 5-minute candle against the 3-candle state machine."""
    c = CandleData(
        open=body.open,
        high=body.high,
        low=body.low,
        close=body.close,
        timestamp=body.timestamp,
        volume=body.volume,
    )
    setup = three_candle_engine.process_candle(c)
    persist_strategy_setup(db, setup)
    return three_candle_engine.get_dashboard_summary()


@router.post("/three-candle/reset")
def reset_strategy_engine(db: Session = Depends(get_db)) -> dict:
    """Reset the 3-candle strategy state to IDLE."""
    global three_candle_engine
    three_candle_engine = ThreeCandleStrategyEngine(instrument_id="NIFTY")
    persist_strategy_setup(db, three_candle_engine.setup)
    return {"message": "3-candle strategy engine reset to IDLE", "summary": three_candle_engine.get_dashboard_summary()}


@router.get("/automation/status")
def automation_status() -> dict:
    """Show automation status with full 3-Candle Breakout Strategy integration."""
    from app.market_data.angel_one_feed import angel_one_feed
    dash = three_candle_engine.get_dashboard_summary()
    live_connected = angel_one_feed.connected
    nifty_ltp = angel_one_feed.last_ltp.get("26000")

    if live_connected:
        reason = "Live data connected. Strategy engine active."
        start_enabled = True
        automation_state = "active" if three_candle_engine.setup.data_feed_valid else "ready"
    else:
        reason = "LIVE DATA NOT CONNECTED. Connect Angel One broker and click 'Start Live Feed' before starting automation."
        start_enabled = False
        automation_state = "stopped"

    return {
        "automation": automation_state,
        "strategy_name": "EXACT_3_CANDLE_BREAKOUT_WITH_SECOND_CANDLE_HIGH_INVALIDATION",
        "setup_state": three_candle_engine.setup.state.value,
        "status_message": three_candle_engine.setup.status_message,
        "entry_mapping": "C1 Red -> C2 breaks C1 low & closes green without high breach -> C3 live break of C2 high",
        "entry_mapping_approved": True,
        "three_candle_setup": dash,
        "volume_rule": {
            "lookback_completed_candles": VolumeRule().lookback,
            "multiplier": str(VolumeRule().multiplier),
            "comparison": "strictly_greater_than",
            "approval": "confirmed",
        },
        "data_source": "live",
        "live_data_connected": live_connected,
        "nifty_ltp": str(nifty_ltp) if nifty_ltp else None,
        "selected_contract_locked": three_candle_engine.setup.selected_contract_id is not None,
        "start_enabled": start_enabled,
        "reason": reason,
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
