import logging
from datetime import datetime, timezone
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
    ThreeCandleSetup,
    ThreeCandleState,
    ThreeCandleStrategyEngine,
    three_candle_engine,
)
from app.strategy.three_candle_service import (
    persist_strategy_setup,
    recover_active_strategy_engine,
)
from app.strategy.user_strategy_registry import (
    get_user_strategy_engine,
    clear_user_strategy_engine,
)
from app.broker.registry import get_user_broker_registry

logger = logging.getLogger(__name__)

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
    """Return comprehensive 3-candle strategy state and dashboard summary for the authenticated user."""
    user_id = db.info.get("user_id")
    engine = get_user_strategy_engine(user_id, db)
    summary = engine.get_dashboard_summary()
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
    """Process a live intrabar tick against the authenticated user's 3-candle state machine."""
    user_id = db.info.get("user_id")
    engine = get_user_strategy_engine(user_id, db)
    ts = body.timestamp or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    setup = engine.process_tick(body.price, ts, is_option_tick=body.is_option_tick)
    persist_strategy_setup(db, setup)
    return engine.get_dashboard_summary()


@router.post("/three-candle/candle")
def process_completed_candle(body: CandleInput, db: Session = Depends(get_db)) -> dict:
    """Process a completed 5-minute candle against the authenticated user's 3-candle state machine."""
    user_id = db.info.get("user_id")
    engine = get_user_strategy_engine(user_id, db)
    ts = body.timestamp if body.timestamp.tzinfo is not None else body.timestamp.replace(tzinfo=timezone.utc)
    c = CandleData(
        open=body.open,
        high=body.high,
        low=body.low,
        close=body.close,
        timestamp=ts,
        volume=body.volume,
    )
    setup = engine.process_candle(c)
    persist_strategy_setup(db, setup)
    return engine.get_dashboard_summary()


@router.post("/three-candle/reset")
def reset_strategy_engine(db: Session = Depends(get_db)) -> dict:
    """Reset the authenticated user's 3-candle strategy state to IDLE."""
    from sqlalchemy import select
    from app.execution.models import PaperPositionRecord
    from app.strategy.models import StrategySetupRecord

    user_id = db.info.get("user_id")
    engine = get_user_strategy_engine(user_id, db)
    # Mark previous unclosed non-terminal setup rows as INVALIDATED so stale setups do not re-hydrate
    if engine.setup.setup_id and engine.setup.state not in (
        ThreeCandleState.IDLE,
        ThreeCandleState.POSITION_CLOSED,
        ThreeCandleState.INVALIDATED,
        ThreeCandleState.EXPIRED,
    ):
        old_rec = db.scalar(select(StrategySetupRecord).where(StrategySetupRecord.setup_id == engine.setup.setup_id))
        if old_rec is not None:
            old_rec.state = ThreeCandleState.INVALIDATED.value
            old_rec.invalidation_reason = "Reset by user"
            db.commit()

    has_open_pos = bool(
        db.scalar(select(PaperPositionRecord.id).where(PaperPositionRecord.status == "OPEN").limit(1))
    )
    engine.setup = ThreeCandleSetup(instrument_id="NIFTY")
    engine.setup.user_id = user_id
    engine.setup.has_active_position = has_open_pos
    persist_strategy_setup(db, engine.setup)
    return {"message": "3-candle strategy engine reset to IDLE", "summary": engine.get_dashboard_summary()}


@router.post("/three-candle/simulate-entry")
def simulate_strategy_entry(db: Session = Depends(get_db)) -> dict:
    """
    Simulates the exact approved 3-candle breakout sequence on NIFTY for the authenticated user:
    1. C1: 5m Red Candle (Open 25880, High 25890, Low 25840, Close 25850)
    2. C2: 5m Green Candle (Open 25845, High 25875, Low 25830, Close 25870)
           (Breaks C1 Low 25840, Closes Green 25870 > 25845, C2 High 25875 <= C1 High 25890)
    3. C3: Intrabar tick breaking C2 High (Price 25878 > C2_HIGH 25875)
    Executes paper BUY entry and creates open position in database.
    """
    from datetime import datetime, timezone, timedelta
    from app.strategy.three_candle_engine import CandleData
    from app.execution.paper_bridge import handle_strategy_signals
    from app.market_data.angel_one_feed import LiveTick

    user_id = db.info.get("user_id")
    engine = get_user_strategy_engine(user_id, db)
    engine.setup = ThreeCandleSetup(instrument_id="NIFTY")
    engine.setup.user_id = user_id
    engine.setup.data_feed_valid = True

    base_time = datetime.now(timezone.utc).replace(second=0, microsecond=0)

    # Candle 1: Completed Red
    c1 = CandleData(
        open=Decimal("25880.00"),
        high=Decimal("25890.00"),
        low=Decimal("25840.00"),
        close=Decimal("25850.00"),
        timestamp=base_time - timedelta(minutes=10),
        volume=1200,
    )
    engine.process_candle(c1)

    # Candle 2: Completed Green, breaks C1 low (25830 < 25840), never breaks C1 high (25875 <= 25890)
    c2 = CandleData(
        open=Decimal("25845.00"),
        high=Decimal("25875.00"),
        low=Decimal("25830.00"),
        close=Decimal("25870.00"),
        timestamp=base_time - timedelta(minutes=5),
        volume=1500,
    )
    engine.process_candle(c2)

    # Candle 3: Intrabar tick breaking C2 high (25878 > 25875)
    breakout_price = Decimal("25878.00")
    engine.process_tick(breakout_price, base_time)

    # Dispatch to execution bridge
    tick = LiveTick(
        token="26000",
        exchange_type=1,
        last_traded_price=breakout_price,
        best_bid=Decimal("151.80"),
        best_ask=Decimal("152.05"),
        volume=2000,
        exchange_timestamp=base_time,
    )
    handle_strategy_signals(engine, tick, user_id=user_id, db=db)
    persist_strategy_setup(db, engine.setup)

    return {
        "success": True,
        "message": "Strategy breakout BUY executed. Position is now OPEN in Overview.",
        "setup_state": engine.setup.state.value,
        "position_open": engine.setup.has_active_position,
        "summary": engine.get_dashboard_summary(),
    }


@router.get("/automation/status")
def automation_status(db: Session = Depends(get_db)) -> dict:
    """Show user-isolated automation status with full 3-Candle Breakout Strategy integration."""
    try:
        from app.market_data.angel_one_feed import angel_one_feed
        from app.broker.base import BrokerType

        user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
        engine = get_user_strategy_engine(user_id, db if hasattr(db, "info") else None)
        broker_reg = get_user_broker_registry(user_id)

        dash = engine.get_dashboard_summary()
        ao_adapter = broker_reg.get_adapter(BrokerType.ANGEL_ONE)
        broker_connected = bool(getattr(ao_adapter, "_connected", False))
        live_connected = bool(getattr(angel_one_feed, "connected", False))
        nifty_ltp = angel_one_feed.last_ltp.get("26000") if hasattr(angel_one_feed, "last_ltp") else None

        # If Angel One is authenticated but feed is not running, auto-start it
        if broker_connected and not getattr(angel_one_feed, "_running", False):
            from app.market_data.routes import start_angel_one_feed_from_broker
            try:
                start_angel_one_feed_from_broker(user_id=user_id, adapter=ao_adapter)
                live_connected = bool(getattr(angel_one_feed, "connected", False))
            except Exception:
                pass

        is_live_mode = broker_reg.is_live_trading_enabled()
        execution_label = "LIVE TRADING" if is_live_mode else "PAPER TRADING"

        if live_connected:
            reason = f"Angel One live feed connected ({execution_label}). Strategy engine ready."
            start_enabled = True
            automation_state = "active" if engine.setup.data_feed_valid else "ready"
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
            "setup_state": engine.setup.state.value,
            "status_message": engine.setup.status_message,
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
            "selected_contract_locked": engine.setup.selected_contract_id is not None,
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
def start_automation(db: Session = Depends(get_db)) -> dict:
    """Start automation with live Angel One data feed for the authenticated user."""
    from app.market_data.angel_one_feed import angel_one_feed
    from app.market_data.routes import start_angel_one_feed_from_broker

    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    engine = get_user_strategy_engine(user_id, db if hasattr(db, "info") else None)

    if not angel_one_feed.connected:
        res = start_angel_one_feed_from_broker(user_id=user_id)
        if not res.get("success") and not res.get("already_running"):
            err_msg = res.get("error")
            detail_msg = f"LIVE DATA NOT CONNECTED. {err_msg}" if err_msg else "LIVE DATA NOT CONNECTED. Connect Angel One broker before starting automation."
            raise HTTPException(
                status_code=409,
                detail=detail_msg,
            )
    engine.setup.data_feed_valid = True
    if hasattr(db, "info"):
        persist_strategy_setup(db, engine.setup)
    return {"success": True, "message": "Automation started successfully with live Angel One market feed."}


@router.post("/automation/stop")
def stop_automation(db: Session = Depends(get_db)) -> dict:
    """Stop the automated strategy execution for the authenticated user."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    engine = get_user_strategy_engine(user_id, db if hasattr(db, "info") else None)
    engine.setup.data_feed_valid = False
    if hasattr(db, "info"):
        persist_strategy_setup(db, engine.setup)
    return {"success": True, "message": "Automation stopped."}
