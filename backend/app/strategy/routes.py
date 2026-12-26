import logging
import threading
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import get_db
from app.strategy.access import hide_strategy, require_open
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
    bind_user_dual_contracts,
    clear_user_strategy_engine,
    get_user_dual_bindings,
    get_user_dual_strategy_engines,
    get_user_strategy_engine,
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


class AutomationStartRequest(BaseModel):
    ce_strike: Optional[float] = None
    pe_strike: Optional[float] = None
    expiry: Optional[str] = None
    ce_lots: int = Field(default=1, ge=1, le=100)
    pe_lots: int = Field(default=1, ge=1, le=100)
    # Which legs to trade; both ON when omitted (the previous behaviour).
    ce_enabled: bool = True
    pe_enabled: bool = True


class AutoStrikeRequest(BaseModel):
    ce_auto_strike: bool
    pe_auto_strike: bool


class AutomationSidesRequest(BaseModel):
    ce_enabled: bool
    pe_enabled: bool


@router.get("/patterns", response_model=list[LLHLEvent], dependencies=[Depends(require_open)])
def pattern_history(
    instrument_id: Annotated[str, Query(min_length=1, max_length=100)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    db: Session = Depends(get_db),
) -> list[LLHLEvent]:
    """Read previously detected structures. This endpoint never starts a scan."""
    return read_structure_events(db, instrument_id, limit)


@router.get("/three-candle/status", include_in_schema=False, dependencies=[Depends(require_open)])
def three_candle_status(db: Session = Depends(get_db)) -> dict:
    """Return comprehensive 3-candle strategy state and dashboard summary for the authenticated user."""
    user_id = db.info.get("user_id")
    engine = get_user_strategy_engine(user_id, db)
    dual = get_user_dual_strategy_engines(user_id, db) if user_id else {}
    summary = engine.get_dashboard_summary()
    if dual:
        summary["ce_setup"] = dual["CE"].get_dashboard_summary()
        summary["pe_setup"] = dual["PE"].get_dashboard_summary()
        summary["dual_bindings"] = get_user_dual_bindings(user_id)
    summary["strategy_rules"] = {
        "timeframe": "5-minute exclusively",
        "candle_1": "Must be bearish (C1_CLOSE < C1_OPEN). Sets reference HIGH and LOW.",
        "candle_2": "Must break C1_LOW, close GREEN, and NEVER exceed C1_HIGH at any point.",
        "candle_3": "Intrabar breakout when live price strictly crosses above C2_HIGH.",
        "stop_loss": "C2_LOW - 0.50 (half a point below the low of the setup's green candle), sold as soon as the price touches it. Dynamic for every setup.",
        "profit_target": "(C2_HIGH - C2_LOW) * 80% (80% of Candle 2 range above entry). Dynamic for every setup.",
    }
    return summary


@router.post("/three-candle/tick", include_in_schema=False, dependencies=[Depends(require_open)])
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


@router.post("/three-candle/candle", include_in_schema=False, dependencies=[Depends(require_open)])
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


class SimulationEntryRequest(BaseModel):
    ce_strike: Optional[float] = None
    pe_strike: Optional[float] = None
    expiry: Optional[str] = None
    side: Literal["CE", "PE"] = "CE"
    # LIVE mode only: the user confirmed that this buys with real money.
    confirm_live: bool = False


@router.post("/three-candle/reset", include_in_schema=False, dependencies=[Depends(require_open)])
def reset_strategy_engine(db: Session = Depends(get_db)) -> dict:
    """Reset the authenticated user's 3-candle strategy state to IDLE across CE, PE, and legacy engines."""
    from sqlalchemy import select
    from app.execution.models import PaperPositionRecord
    from app.execution.live_state import contract_locked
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
    was_running = engine.setup.data_feed_valid
    engine.setup = ThreeCandleSetup(instrument_id="NIFTY")
    engine.setup.user_id = user_id
    engine.setup.data_feed_valid = was_running  # reset must never start the algo
    engine.setup.has_active_position = has_open_pos
    persist_strategy_setup(db, engine.setup)

    if user_id:
        dual = get_user_dual_strategy_engines(user_id, db)
        for side, side_engine in dual.items():
            if contract_locked(user_id, side_engine.setup):
                continue
            sym = side_engine.setup.selected_contract_id or f"NIFTY_{side}"
            was_valid = side_engine.setup.data_feed_valid
            live_prem = side_engine.setup.option_live_premium
            side_engine.setup = ThreeCandleSetup(
                instrument_id=sym,
                selected_contract_id=sym,
                data_feed_valid=was_valid,
                option_live_premium=live_prem,
            )
            side_engine.setup.user_id = user_id
            persist_strategy_setup(db, side_engine.setup)

    return {"message": "3-candle strategy engine reset to IDLE", "summary": engine.get_dashboard_summary()}


@router.post("/three-candle/simulate-entry", include_in_schema=False)
def test_buy(
    body: Optional[SimulationEntryRequest] = None,
    db: Session = Depends(get_db),
) -> dict:
    result = simulate_strategy_entry(body, db)
    if not db.info.get("strategy_open", True):
        result.pop("summary", None)
    return result


def simulate_strategy_entry(body: Optional[SimulationEntryRequest], db: Session) -> dict:
    """
    Tests the approved 3-candle breakout entry on the user's selected NIFTY CE/PE strike
    using that strike's live option rate (never fixed prices when a live strike quote exists).
    """
    from datetime import datetime, timezone, timedelta
    from app.strategy.three_candle_engine import CandleData
    from app.execution.paper_bridge import handle_strategy_signals, resolve_live_option_price
    from app.market_data.angel_one_feed import LiveTick

    user_id = db.info.get("user_id")
    target_side = body.side if body else "CE"

    base_time = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    if user_id and get_user_broker_registry(user_id, db=db).is_live_trading_enabled() \
            and not (body and body.confirm_live):
        raise HTTPException(
            status_code=409,
            detail="LIVE mode is ON: TEST BUY sends a REAL order with real money. Confirm it, or switch to PAPER first.",
        )
    if user_id:
        bindings = bind_user_dual_contracts(
            user_id=user_id,
            db=db,
            ce_strike=body.ce_strike if body else None,
            pe_strike=body.pe_strike if body else None,
            expiry=body.expiry if body else None,
        )
        dual = get_user_dual_strategy_engines(user_id, db)
        target_engine = dual[target_side]
        meta = bindings.get(target_side, {})
        target_symbol = meta.get("symbol") or target_engine.setup.selected_contract_id or f"NIFTY_{target_side}"
        tok = str(meta.get("token") or "SIM_OPT")
        lots = max(1, int(meta.get("lots", 1)))

        live_rate, is_live_broker = resolve_live_option_price(
            target_symbol,
            user_id=user_id,
            setup_premium=target_engine.setup.option_live_premium,
            db=db,
        )
        if live_rate is None or live_rate <= 0:
            if is_live_broker:
                raise HTTPException(
                    status_code=409,
                    detail=f"Live quote for {target_symbol} is not available yet. Refresh market quotes first.",
                )
            live_rate = Decimal("125.00")

        if target_engine.setup.has_active_position or target_engine.setup.state in (
            ThreeCandleState.ORDER_PENDING,
            ThreeCandleState.EXIT_ORDER_PENDING,
        ):
            raise HTTPException(
                status_code=409,
                detail=f"{target_side} already has an open/pending position on {target_engine.setup.selected_contract_id}.",
            )

        step = max(Decimal("1.00"), (live_rate * Decimal("0.04")).quantize(Decimal("0.05")))
        prev_valid = target_engine.setup.data_feed_valid
        target_engine.setup = ThreeCandleSetup(
            instrument_id=target_symbol,
            selected_contract_id=target_symbol,
            option_live_premium=live_rate,
            data_feed_valid=True,
        )
        target_engine.setup.user_id = user_id

        # C1 Red around selected strike rate
        c1 = CandleData(
            open=live_rate,
            high=live_rate + step,
            low=max(Decimal("1.00"), live_rate - step * 2),
            close=max(Decimal("1.05"), live_rate - step),
            timestamp=base_time - timedelta(minutes=10),
            volume=1200,
        )
        target_engine.process_candle(c1)

        # C2 Green breaking C1 Low without breaching C1 High
        c2_low = max(Decimal("0.50"), c1.low - (step * Decimal("0.5")).quantize(Decimal("0.05")))
        c2_high = (c1.high - (step * Decimal("0.3")).quantize(Decimal("0.05"))).quantize(Decimal("0.05"))
        c2 = CandleData(
            open=c2_low + Decimal("0.20"),
            high=c2_high,
            low=c2_low,
            close=max(c2_low + Decimal("0.40"), c2_high - Decimal("0.25")),
            timestamp=base_time - timedelta(minutes=5),
            volume=1500,
        )
        target_engine.process_candle(c2)

        # C3 Live tick strictly crossing C2_HIGH using selected strike's rate
        breakout_price = max(live_rate, c2.high + Decimal("0.25"))
        target_engine.process_tick(breakout_price, base_time)
        tick = LiveTick(
            token=tok,
            exchange_type=2,
            last_traded_price=breakout_price,
            best_bid=max(Decimal("0.05"), breakout_price - Decimal("0.10")),
            best_ask=breakout_price,
            volume=2000,
            exchange_timestamp=base_time,
        )
        handle_strategy_signals(target_engine, tick, user_id=user_id, db=db, side=target_side, lots=lots)
        target_engine.setup.data_feed_valid = prev_valid
        persist_strategy_setup(db, target_engine.setup)

        pending_live = target_engine.setup.state == ThreeCandleState.ORDER_PENDING
        if not target_engine.setup.has_active_position and not pending_live:
            raise HTTPException(
                status_code=409,
                detail=target_engine.setup.status_message or f"Order rejected for {target_symbol}.",
            )

        return {
            "success": True,
            "message": (
                f"LIVE BUY order sent to broker for {target_symbol} (order {target_engine.setup.order_id}); awaiting fill confirmation."
                if pending_live
                else f"Strategy breakout BUY executed on {target_symbol} @ ₹{target_engine.setup.option_entry_avg_price or breakout_price}."
            ),
            "setup_state": target_engine.setup.state.value,
            "position_open": target_engine.setup.has_active_position,
            "summary": target_engine.get_dashboard_summary(),
        }

    # Offline unauthenticated fallback (for isolated unit tests)
    engine = get_user_strategy_engine(user_id, db)
    engine.setup = ThreeCandleSetup(instrument_id="NIFTY")
    engine.setup.user_id = user_id
    engine.setup.data_feed_valid = True
    c1 = CandleData(
        open=Decimal("25880.00"),
        high=Decimal("25890.00"),
        low=Decimal("25840.00"),
        close=Decimal("25850.00"),
        timestamp=base_time - timedelta(minutes=10),
        volume=1200,
    )
    engine.process_candle(c1)
    c2 = CandleData(
        open=Decimal("25845.00"),
        high=Decimal("25875.00"),
        low=Decimal("25830.00"),
        close=Decimal("25870.00"),
        timestamp=base_time - timedelta(minutes=5),
        volume=1500,
    )
    engine.process_candle(c2)
    breakout_price = Decimal("25878.00")
    engine.process_tick(breakout_price, base_time)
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
    """The user's automation status; the strategy in it only while the Strategy page is unlocked."""
    status = _automation_status(db)
    # Known for every web request (set at sign-in check); absent only when the server asks itself.
    opened = getattr(db, "info", {}).get("strategy_open", True) if hasattr(db, "info") else True
    return {**(status if opened else hide_strategy(status)), "strategy_open": opened}


def _automation_status(db: Session) -> dict:
    """User-isolated automation status with full 3-Candle Breakout Strategy integration."""
    try:
        from app.market_data.angel_one_feed import angel_one_feed
        from app.broker.base import BrokerType
        from app.execution.live_alerts import notices as live_notices
        from app.execution.live_monitor import problems as live_problems
        from app.risk.square_off import latest_risk_event

        user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
        engine = get_user_strategy_engine(user_id, db if hasattr(db, "info") else None)
        dual = get_user_dual_strategy_engines(user_id, db if hasattr(db, "info") else None) if user_id else {}
        broker_reg = get_user_broker_registry(user_id, db if hasattr(db, "info") else None)

        dash = engine.get_dashboard_summary()
        if dual:
            dash["ce_setup"] = dual["CE"].get_dashboard_summary()
            dash["pe_setup"] = dual["PE"].get_dashboard_summary()
            dash["dual_bindings"] = get_user_dual_bindings(user_id)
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

        # Single source of truth: the persisted Start/Pause switch.
        from app.strategy.algo_state import is_algo_running, resume_user_algo, sync_engines_with_run_state

        is_algo_active = is_algo_running(user_id, db) if user_id else bool(engine.setup.data_feed_valid)
        if user_id:
            if is_algo_active and not get_user_dual_bindings(user_id):
                # Running algo lost its in-memory contract bindings (server restart): re-attach.
                try:
                    resume_user_algo(user_id, db)
                except Exception as resume_exc:
                    logger.warning("Algo resume failed for %s: %s", user_id, resume_exc)
            sync_engines_with_run_state(user_id, db)
        if live_connected:
            reason = f"Angel One live feed connected ({execution_label}). Dual CE & PE strategy monitoring ready."
            start_enabled = True
            automation_state = "active" if is_algo_active else "ready"
        elif broker_connected:
            reason = f"Angel One authenticated ({execution_label}). Click 'Start Algo' to stream CE & PE ticks and execute."
            start_enabled = True
            automation_state = "ready"
        else:
            reason = "Connect Angel One broker to stream live ticks and execute strategy."
            start_enabled = False
            automation_state = "stopped"
        if is_algo_active and automation_state != "active":
            # Algo switch is ON (e.g. broker/feed reconnecting): show it as running so it can be paused.
            automation_state = "active"
            reason = f"Algo is running. {reason}"

        return {
            "automation": automation_state,
            "strategy_name": "EXACT_3_CANDLE_BREAKOUT_WITH_SECOND_CANDLE_HIGH_INVALIDATION",
            "setup_state": engine.setup.state.value,
            "status_message": engine.setup.status_message,
            "entry_mapping": "C1 Red -> C2 breaks C1 low & closes green without high breach -> C3 live break of C2 high",
            "entry_mapping_approved": True,
            "three_candle_setup": dash,
            "ce_setup": dash.get("ce_setup"),
            "pe_setup": dash.get("pe_setup"),
            "dual_bindings": dash.get("dual_bindings"),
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
            "risk_event": latest_risk_event(user_id),
            "enabled_sides": _enabled_sides_for(user_id, db),
            "auto_strike": _auto_strike_for(user_id, db),
            "live_problems": live_problems(user_id) if is_live_mode else [],
            "live_notices": live_notices(user_id) if is_live_mode else [],
        }
    except Exception as exc:
        logger.exception("Error reading automation_status: %s", exc)
        # Show what is really known (from memory), never "PAPER / stopped" by default.
        from app.execution.live_state import is_live_now
        from app.strategy.algo_state import last_known_running

        uid = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
        live, running = is_live_now(uid), last_known_running(uid)
        return {
            "automation": "active" if running else "stopped",
            "status_error": True,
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
            "reason": "Status could not be read just now; showing the last known state.",
            "execution_mode": "LIVE" if live else "PAPER",
            "live_order_execution": live,
        }


def _enabled_sides_for(user_id: Optional[str], db: Session) -> dict[str, bool]:
    from app.strategy.algo_state import enabled_sides

    return enabled_sides(user_id, db if hasattr(db, "info") else None)


def _auto_strike_for(user_id: Optional[str], db: Session) -> dict[str, bool]:
    from app.strategy.algo_state import auto_strike_sides

    return auto_strike_sides(user_id, db if hasattr(db, "info") else None)


@router.put("/automation/auto-strike")
def set_automation_auto_strike(body: AutoStrikeRequest, db: Session = Depends(get_db)) -> dict:
    """Switch Auto-Strike ON / OFF per leg. ON: the leg's strike follows the ATM in full hundreds."""
    from app.strategy.algo_state import set_auto_strike

    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    sides = set_auto_strike(user_id, body.ce_auto_strike, body.pe_auto_strike, db if hasattr(db, "info") else None)
    on = [s for s in ("CE", "PE") if sides[s]]
    return {
        "success": True,
        "auto_strike": sides,
        "message": f"Auto-strike ON for {' & '.join(on)}." if on else "Auto-strike OFF.",
    }


def _assert_algo_start_allowed(db: Session) -> None:
    """Strict guard: never start the algo while emergency stop is active or after square-off time."""
    from app.risk.service import read_risk_settings
    from app.risk.square_off import intraday_square_off_window_closed

    risk = read_risk_settings(db)
    if risk.emergency_stop:
        raise HTTPException(
            status_code=409,
            detail="Emergency stop is ACTIVE. Reset the emergency stop before starting the algo.",
        )
    if intraday_square_off_window_closed(db):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Intraday square-off time ({risk.square_off_time.strftime('%H:%M')} IST) has passed. "
                "Algo cannot be started again today."
            ),
        )


def _assert_live_ready(user_id: Optional[str], db: Session, body: Optional[AutomationStartRequest] = None) -> None:
    """LIVE: find out now, not at the first breakout, that Angel One would refuse the order."""
    from app.execution import live_monitor
    from app.execution.live_lease import live_lease

    registry = get_user_broker_registry(user_id, db=db)
    if not user_id or not registry.is_live_trading_enabled():
        return
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.core.market_calendar import closed_reason
    from app.risk.guard import freeze_block_reason

    closed = closed_reason(datetime.now(ZoneInfo("Asia/Kolkata")).date())
    if closed:
        raise HTTPException(status_code=409, detail=f"LIVE algo not started: the market is closed today ({closed}).")
    if body is not None:
        lots = max([body.ce_lots] * body.ce_enabled + [body.pe_lots] * body.pe_enabled, default=1)
        too_many = freeze_block_reason(lots, None)
        if too_many:
            raise HTTPException(status_code=409, detail=f"LIVE algo not started: {too_many}.")
    adapter = registry.get_adapter(registry.selected_broker)
    problem = adapter.session_problem() if hasattr(adapter, "session_problem") else None
    if problem:
        raise HTTPException(status_code=409, detail=f"LIVE algo not started. {problem}")
    if not live_lease.ensure_owner():
        raise HTTPException(status_code=409, detail=(
            f"LIVE algo not started here: another server ({live_lease.holder or 'unknown'}) handles LIVE orders. "
            "Use the main website."))
    live_monitor.clear(user_id, "login")


def _persist_setups_in_background(db: Session, user_id: Optional[str], setups: list) -> None:
    """Save the engines' setups without making Start / Pause Algo wait on them.

    The engines are already updated in memory and the running flag is saved before the response;
    these setup snapshots are only bookkeeping, so on a network database they are written on a
    background thread instead of costing several database round trips before the answer.
    """
    dialect = db.bind.dialect.name if getattr(db, "bind", None) is not None else ""
    if not user_id or dialect == "sqlite":
        for setup in setups:
            persist_strategy_setup(db, setup)
        return

    def _write() -> None:
        from app.db import SessionLocal

        try:
            with SessionLocal() as session:
                session.info["user_id"] = user_id
                for setup in setups:
                    persist_strategy_setup(session, setup)
        except Exception as exc:
            logger.warning("Start Algo: background setup persist failed for %s: %s", user_id, exc)

    threading.Thread(target=_write, name="algo-start-persist", daemon=True).start()


@router.post("/automation/start")
def start_automation(
    body: Optional[AutomationStartRequest] = None,
    db: Session = Depends(get_db),
) -> dict:
    """Start simultaneous dual NIFTY CE & NIFTY PE automation with live Angel One data feed."""
    from app.market_data.angel_one_feed import angel_one_feed, MODE_LTP
    from app.market_data.routes import start_angel_one_feed_from_broker

    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    engine = get_user_strategy_engine(user_id, db if hasattr(db, "info") else None)

    if body is not None and not (body.ce_enabled or body.pe_enabled):
        raise HTTPException(status_code=400, detail="Select at least one of CE or PE to start the algo.")

    if hasattr(db, "info"):
        _assert_algo_start_allowed(db)
        _assert_live_ready(user_id, db, body)

    if not angel_one_feed.connected:
        res = start_angel_one_feed_from_broker(user_id=user_id)
        if not res.get("success") and not res.get("already_running"):
            err_msg = res.get("error")
            detail_msg = f"LIVE DATA NOT CONNECTED. {err_msg}" if err_msg else "LIVE DATA NOT CONNECTED. Connect Angel One broker before starting automation."
            raise HTTPException(
                status_code=409,
                detail=detail_msg,
            )

    # Save the CE / PE choice before the engines switch on, so a leg left OFF never sees a tick.
    sides = {"CE": True, "PE": True}
    if hasattr(db, "info"):
        from app.strategy.algo_state import set_enabled_sides

        sides = set_enabled_sides(
            user_id,
            body.ce_enabled if body else True,
            body.pe_enabled if body else True,
            db,
        )

    bindings = bind_user_dual_contracts(
        user_id=user_id,
        db=db if hasattr(db, "info") else None,
        ce_strike=body.ce_strike if body else None,
        pe_strike=body.pe_strike if body else None,
        expiry=body.expiry if body else None,
        ce_lots=body.ce_lots if body else None,
        pe_lots=body.pe_lots if body else None,
        activate=True,
    )

    # Ensure both CE & PE NFO option tokens are subscribed immediately for sub-second ticks
    for side in ("CE", "PE"):
        tok = bindings.get(side, {}).get("token")
        if tok:
            try:
                angel_one_feed.subscribe(str(tok), exchange_type=2, mode=MODE_LTP)
            except Exception:
                pass

    engine.setup.data_feed_valid = True
    dual = get_user_dual_strategy_engines(user_id, db if hasattr(db, "info") else None)
    for side_engine in dual.values():
        side_engine.setup.data_feed_valid = True

    if hasattr(db, "info"):
        from app.strategy.algo_state import set_algo_running

        _persist_setups_in_background(db, user_id, [engine.setup, *[e.setup for e in dual.values()]])

        set_algo_running(
            user_id,
            True,
            db,
            ce_strike=bindings.get("CE", {}).get("strike"),
            pe_strike=bindings.get("PE", {}).get("strike"),
            expiry=(body.expiry if body and body.expiry else bindings.get("CE", {}).get("expiry_date")),
            ce_lots=body.ce_lots if body else None,
            pe_lots=body.pe_lots if body else None,
        )

    ce_sym = bindings.get("CE", {}).get("symbol", "NIFTY CE")
    pe_sym = bindings.get("PE", {}).get("symbol", "NIFTY PE")
    if sides["CE"] and sides["PE"]:
        message = f"Dual Algo started! Monitoring {ce_sym} and {pe_sym} simultaneously on live feed."
    else:
        only = ce_sym if sides["CE"] else pe_sym
        message = f"Algo started! Monitoring only {only} on live feed."
    return {
        "success": True,
        "message": message,
        "bindings": bindings,
        "enabled_sides": sides,
    }


@router.put("/automation/sides")
def set_automation_sides(body: AutomationSidesRequest, db: Session = Depends(get_db)) -> dict:
    """Switch the CE / PE legs ON or OFF, before or while the algo runs.

    A leg switched OFF starts no new setup and takes no new entry; a position it already holds
    stays protected by its SL / target. A leg switched ON while the algo runs starts fresh,
    looking for a new setup from the next completed candle.
    """
    from app.strategy.algo_state import enabled_sides, is_algo_running, set_enabled_sides

    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    sess = db if hasattr(db, "info") else None
    before = enabled_sides(user_id, sess)
    try:
        after = set_enabled_sides(user_id, body.ce_enabled, body.pe_enabled, sess)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    running = is_algo_running(user_id, sess) if user_id else False
    if user_id:
        dual = get_user_dual_strategy_engines(user_id, sess)
        for side, eng in dual.items():
            if before.get(side) == after.get(side):
                continue
            # Drop any half-formed setup of the switched leg (same as the algo being paused for it),
            # so a leg turned back ON never acts on candles it did not watch. Open positions are untouched.
            eng.set_data_feed_status(False)
            eng.setup.data_feed_valid = running
        if dual:
            _persist_setups_in_background(db, user_id, [e.setup for e in dual.values()])

    on = [s for s in ("CE", "PE") if after[s]]
    return {
        "success": True,
        "enabled_sides": after,
        "message": f"Algo will trade {' & '.join(on)} only." if len(on) == 1 else "Algo will trade both CE & PE.",
    }


@router.post("/automation/stop")
def stop_automation(db: Session = Depends(get_db)) -> dict:
    """Stop the automated strategy execution for the authenticated user across CE, PE, and legacy engines."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    engine = get_user_strategy_engine(user_id, db if hasattr(db, "info") else None)
    engine.setup.data_feed_valid = False
    dual = get_user_dual_strategy_engines(user_id, db if hasattr(db, "info") else None) if user_id else {}
    for side_engine in dual.values():
        side_engine.setup.data_feed_valid = False
    if hasattr(db, "info"):
        _persist_setups_in_background(db, user_id, [engine.setup, *[e.setup for e in dual.values()]])
        from app.strategy.algo_state import set_algo_running

        set_algo_running(user_id, False, db, reason="PAUSED")
    return {"success": True, "message": "Automation stopped for NIFTY CE & NIFTY PE."}
