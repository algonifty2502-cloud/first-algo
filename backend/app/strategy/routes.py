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
    three_candle_engine,
)
from app.strategy.three_candle_service import (
    persist_strategy_setup,
    recover_active_strategy_engine,
)

router = APIRouter(prefix="/api/v1/strategy", tags=["strategy"])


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
        "stop_loss": "Strictly C2_LOW (low of setup green candle). Dynamic for every setup.",
        "profit_target": "(C2_HIGH - C2_LOW) * 80% (80% of Candle 2 range above entry). Dynamic for every setup.",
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
    three_candle_engine.setup = ThreeCandleSetup(instrument_id="NIFTY")
    persist_strategy_setup(db, three_candle_engine.setup)
    return {"message": "3-candle strategy engine reset to IDLE", "summary": three_candle_engine.get_dashboard_summary()}


@router.get("/automation/status")
def automation_status() -> dict:
    """Show automation status with full 3-Candle Breakout Strategy integration."""
    try:
        from app.market_data.angel_one_feed import angel_one_feed
        from app.broker.registry import multi_broker_registry
        from app.broker.base import BrokerType

        dash = three_candle_engine.get_dashboard_summary()
        ao_adapter = multi_broker_registry.get_adapter(BrokerType.ANGEL_ONE)
        broker_connected = bool(getattr(ao_adapter, "_connected", False))
        live_connected = bool(getattr(angel_one_feed, "connected", False))
        nifty_ltp = angel_one_feed.last_ltp.get("26000") if hasattr(angel_one_feed, "last_ltp") else None

        # If Angel One is authenticated but feed is not running, auto-start it
        if broker_connected and not getattr(angel_one_feed, "_running", False):
            from app.market_data.routes import start_angel_one_feed_from_broker
            try:
                start_angel_one_feed_from_broker()
                live_connected = bool(getattr(angel_one_feed, "connected", False))
            except Exception:
                pass

        if hasattr(multi_broker_registry, "is_live_trading_enabled"):
            is_live_mode = multi_broker_registry.is_live_trading_enabled()
        else:
            is_live_mode = bool(getattr(multi_broker_registry, "live_trading_enabled", False))

        execution_label = "LIVE TRADING" if is_live_mode else "PAPER TRADING"

        if live_connected:
            reason = f"Angel One live feed connected ({execution_label}). Strategy engine ready."
            start_enabled = True
            automation_state = "active" if three_candle_engine.setup.data_feed_valid else "ready"
        elif broker_connected:
            reason = f"Angel One authenticated ({execution_label}). Click 'Start Algo' to stream ticks and execute."
            start_enabled = True
            automation_state = "ready"
        else:
            reason = "Connect Angel One broker to stream live ticks and execute strategy."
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
            "data_source": "live" if live_connected else "disconnected",
            "live_data_connected": live_connected,
            "nifty_ltp": str(nifty_ltp) if nifty_ltp else None,
            "selected_contract_locked": three_candle_engine.setup.selected_contract_id is not None,
            "start_enabled": start_enabled,
            "reason": reason,
            "execution_mode": "LIVE" if is_live_mode else "PAPER",
            "live_order_execution": is_live_mode,
        }
    except Exception as exc:
        logger.exception("Error reading automation_status: %s", exc)
        return {
            "automation": "stopped",
            "strategy_name": "EXACT_3_CANDLE_BREAKOUT_WITH_SECOND_CANDLE_HIGH_INVALIDATION",
            "setup_state": "IDLE",
            "status_message": f"Strategy engine status check: {exc}",
            "entry_mapping": "C1 Red -> C2 breaks C1 low & closes green without high breach -> C3 live break of C2 high",
            "entry_mapping_approved": True,
            "three_candle_setup": None,
            "volume_rule": {"lookback_completed_candles": 5, "multiplier": "1.0", "comparison": "strictly_greater_than", "approval": "confirmed"},
            "data_source": "disconnected",
            "live_data_connected": False,
            "nifty_ltp": None,
            "selected_contract_locked": False,
            "start_enabled": False,
            "reason": "Strategy status unavailable.",
            "execution_mode": "PAPER",
            "live_order_execution": False,
        }


@router.post("/automation/start")
def start_automation() -> dict:
    """Start automation with live Angel One data feed."""
    from app.market_data.angel_one_feed import angel_one_feed
    from app.market_data.routes import start_angel_one_feed_from_broker
    if not angel_one_feed.connected:
        res = start_angel_one_feed_from_broker()
        if not res.get("success") and not res.get("already_running"):
            err_msg = res.get("error")
            detail_msg = f"LIVE DATA NOT CONNECTED. {err_msg}" if err_msg else "LIVE DATA NOT CONNECTED. Connect Angel One broker before starting automation."
            raise HTTPException(
                status_code=409,
                detail=detail_msg,
            )
    three_candle_engine.setup.data_feed_valid = True
    return {"success": True, "message": "Automation started successfully with live Angel One market feed."}


@router.post("/automation/stop")
def stop_automation() -> dict:
    """Stop the automated strategy execution."""
    three_candle_engine.setup.data_feed_valid = False
    return {"success": True, "message": "Automation stopped."}
