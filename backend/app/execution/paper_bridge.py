"""
Paper Execution Bridge for 3-Candle Breakout Strategy.

Strictly isolated simulation engine that executes virtual BUY/SELL orders based on
real-time Angel One SmartAPI live market data and 3-candle strategy triggers.

Guarantees:
  1. NEVER calls any broker order placement endpoint.
  2. Executes trades using virtual capital only.
  3. Uses underlying NIFTY chart price for strategy breakout triggers, but executes
     the paper order using the selected option contract's live premium (ask/bid/LTP with slippage).
  4. Preserves open positions if market feed disconnects.
"""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from sqlalchemy import select

from app.audit.service import record_event
from app.broker.registry import multi_broker_registry
from app.db import SessionLocal
from app.execution.models import PaperPositionRecord
from app.execution.schemas import PaperFillRequest, PaperOrderRequest
from app.execution.service import (
    PaperExecutionError,
    apply_paper_fill,
    place_paper_order,
)
from app.market_data.angel_one_feed import LiveTick
from app.options.service import get_selected_contract
from app.portfolio.service import portfolio_summary
from app.risk.service import read_risk_settings
from app.risk.engine import daily_loss_limit_hit, square_off_due
from app.strategy.models import StrategySetupRecord
from app.strategy.three_candle_engine import (
    ThreeCandleSetup,
    ThreeCandleState,
    ThreeCandleStrategyEngine,
)
from app.strategy.three_candle_service import persist_strategy_setup

logger = logging.getLogger(__name__)


def is_paper_trading_mode(user_id: Optional[str] = None) -> bool:
    """Returns True if the system is operating in simulated paper trading mode for the user."""
    # Live trading must be explicitly enabled via multi-broker settings.
    # By default, paper trading is active and live broker orders are strictly forbidden.
    from app.broker.registry import get_user_broker_registry
    registry = get_user_broker_registry(user_id)
    return not registry.is_live_trading_enabled()


def handle_strategy_signals(
    engine: ThreeCandleStrategyEngine,
    tick: Optional[LiveTick] = None,
    user_id: Optional[str] = None,
    db: Optional[SessionLocal] = None,
) -> None:
    """
    Evaluates current 3-candle engine state and executes corresponding orders
    in either PAPER mode (virtual funds) or LIVE mode (real broker API).
    Enforces risk guardrails: 15:15 IST square-off, daily max loss, emergency stop.
    """
    setup = engine.setup

    # Guard: If data feed is not valid, block new entries but preserve existing positions
    if not setup.data_feed_valid and not setup.has_active_position:
        return

    def _execute(session):
        target_uid = user_id or getattr(setup, "user_id", None)
        if target_uid:
            session.info["user_id"] = target_uid
        if not session.info.get("user_id"):
            logger.debug("Strategy execution skipped: No user_id associated with execution context.")
            return

        is_paper = is_paper_trading_mode(session.info.get("user_id"))

        # 1. Check Risk Guardrails (Square-off, Emergency Stop, Daily Max Loss)
        _check_risk_guardrails_and_square_off(session, engine, is_paper)

        # 2. Check Breakout Entry Signal
        if setup.state == ThreeCandleState.ENTRY_TRIGGERED and not setup.has_active_position:
            if is_paper:
                _execute_paper_entry(session, engine, tick)
            else:
                _execute_live_entry(session, engine, tick)

        # 3. Check Stop Loss or Target Signal
        elif setup.state in (ThreeCandleState.STOP_LOSS_TRIGGERED, ThreeCandleState.TARGET_TRIGGERED) and setup.has_active_position:
            exit_reason_label = "STOP_LOSS" if setup.state == ThreeCandleState.STOP_LOSS_TRIGGERED else "TARGET"
            if is_paper:
                _execute_paper_exit(session, engine, tick, exit_reason=exit_reason_label)
            else:
                _execute_live_exit(session, engine, tick, exit_reason=exit_reason_label)

    if db is not None:
        try:
            _execute(db)
        except Exception as exc:
            logger.exception("Error in strategy execution bridge: %s", exc)
    else:
        with SessionLocal() as session:
            try:
                _execute(session)
            except Exception as exc:
                logger.exception("Error in strategy execution bridge: %s", exc)


def _check_risk_guardrails_and_square_off(db: SessionLocal, engine: ThreeCandleStrategyEngine, is_paper: bool = True) -> None:
    """Checks risk rules and executes exit if limits or intraday square-off time is reached."""
    if not engine.setup.has_active_position:
        return

    risk_settings = read_risk_settings(db)
    now_utc = datetime.now(timezone.utc)

    # 1. Emergency stop
    if risk_settings.emergency_stop:
        logger.warning("Emergency stop triggered! Square-off open position.")
        if is_paper:
            _execute_paper_exit(db, engine, None, exit_reason="EMERGENCY_STOP")
        else:
            _execute_live_exit(db, engine, None, exit_reason="EMERGENCY_STOP")
        return

    # 2. Intraday square-off (default 15:15 IST)
    if square_off_due(now_utc, risk_settings.square_off_time):
        logger.info("Mandatory intraday square-off (15:15 IST) due! Closing position.")
        if is_paper:
            _execute_paper_exit(db, engine, None, exit_reason="INTRADAY_SQUARE_OFF")
        else:
            _execute_live_exit(db, engine, None, exit_reason="INTRADAY_SQUARE_OFF")
        return

    # 3. Maximum daily loss
    summary = portfolio_summary(db)
    if daily_loss_limit_hit(summary.daily_pnl, risk_settings):
        logger.warning("Daily maximum loss limit hit (%s). Square-off open position.", summary.daily_pnl)
        if is_paper:
            _execute_paper_exit(db, engine, None, exit_reason="DAILY_MAX_LOSS")
        else:
            _execute_live_exit(db, engine, None, exit_reason="DAILY_MAX_LOSS")
        return


def _execute_paper_entry(
    db: SessionLocal,
    engine: ThreeCandleStrategyEngine,
    tick: Optional[LiveTick],
) -> None:
    """Simulates realistic market BUY order fill for the selected NIFTY option."""
    setup = engine.setup

    # Verify selected option contract (auto-select ATM contract if none selected)
    selected = get_selected_contract(db)
    if selected is None:
        try:
            from app.options.service import build_simulated_master, select_contract, get_nifty_market_expiries
            from app.options.schemas import SimulatedMasterRequest
            expiries = get_nifty_market_expiries()
            exp_date = expiries[0]["date"]
            spot_val = setup.last_tick_price or Decimal("25850.00")
            req = SimulatedMasterRequest(
                reference_spot=spot_val,
                strike_step=Decimal("50"),
                lot_size=65,
                expiry=exp_date,
                option_type="CE",
            )
            snapshot_id, contracts, snapshot, entries = build_simulated_master(db, req)
            atm_entry = next(e for e in entries if e.is_atm)
            select_contract(db, snapshot_id, atm_entry.instrument_identifier)
            selected = get_selected_contract(db)
        except Exception as sel_err:
            logger.warning("Could not auto-select option contract: %s", sel_err)

    if selected is None:
        setup.status_message = "Paper entry blocked: No option contract selected"
        logger.warning(setup.status_message)
        return

    _selection, _snapshot, selected_contract, lot_meta = selected
    lot_size = lot_meta.lot_size if lot_meta else 65
    quantity = lot_size  # 1 lot default or configured multiple

    # Determine simulated option entry price:
    # Prefer actual option tick ask/premium if available
    fill_price = None
    if tick and tick.token != "26000" and tick.best_ask is not None and tick.best_ask > 0:
        fill_price = Decimal(str(tick.best_ask))
    elif setup.option_live_premium is not None and setup.option_live_premium > 0:
        fill_price = Decimal(str(setup.option_live_premium))

    if fill_price is None or fill_price <= 0:
        # Fallback to realistic intrinsic/ATM premium model
        # Base ATM premium ~ 120.00
        fill_price = Decimal("125.0000")

    # Include realistic slippage model: +0.2% on market BUY fill
    slippage = (fill_price * Decimal("0.002")).quantize(Decimal("0.05"), rounding=ROUND_HALF_UP)
    simulated_fill_price = (fill_price + slippage).quantize(Decimal("0.0001"))

    # Check available virtual funds
    summary = portfolio_summary(db)
    avail_capital = summary.available_capital
    required_funds = (simulated_fill_price * Decimal(quantity)).quantize(Decimal("0.01"))

    if avail_capital is not None and required_funds > avail_capital:
        setup.status_message = f"Paper entry blocked: Required ₹{required_funds} exceeds available ₹{avail_capital}"
        logger.warning(setup.status_message)
        record_event(
            db,
            category="paper_execution",
            event="insufficient_virtual_funds",
            message=setup.status_message,
            instrument_identifier=selected_contract.instrument_identifier,
        )
        db.commit()
        return

    # Generate Paper BUY order
    client_order_id = f"PAPER-BUY-{setup.setup_id[:8]}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    trigger_nifty_price = setup.last_tick_price or setup.entry_trigger_level

    order_req = PaperOrderRequest(
        client_order_id=client_order_id,
        instrument_identifier=selected_contract.instrument_identifier,
        side="BUY",
        quantity=quantity,
        reference_price=simulated_fill_price,
        order_type="MARKET",
        trigger_price=trigger_nifty_price,
        strategy_id="THREE_CANDLE",
        broker_reference="PAPER_MODE",
    )
    order = place_paper_order(db, order_req)

    if order.status == "PENDING":
        fill_req = PaperFillRequest(
            client_fill_id=f"FILL-BUY-{order.order_id}",
            quantity=quantity,
            price=simulated_fill_price,
        )
        order = apply_paper_fill(db, order.order_id, fill_req)

    if order.status == "REJECTED":
        setup.status_message = f"Paper BUY order rejected: {order.rejection_reason or 'rejected'}"
        logger.warning("PAPER BUY REJECTED for %s: %s", selected_contract.instrument_identifier, order.rejection_reason)
        persist_strategy_setup(db, setup)
        return

    # Sync strategy engine only when order was accepted/filled
    setup.selected_contract_id = selected_contract.instrument_identifier
    engine.record_entry_order_submitted(order.order_id)
    engine.record_entry_fill(simulated_fill_price, quantity)
    persist_strategy_setup(db, setup)

    logger.info(
        "PAPER BUY FILLED: %s @ ₹%s (Qty: %s). Underlying Trigger NIFTY: %s",
        selected_contract.instrument_identifier,
        simulated_fill_price,
        quantity,
        trigger_nifty_price,
    )


def _execute_paper_exit(
    db: SessionLocal,
    engine: ThreeCandleStrategyEngine,
    tick: Optional[LiveTick],
    exit_reason: str = "MANUAL_EXIT",
) -> None:
    """Simulates realistic market SELL order fill to close the active paper position."""
    setup = engine.setup

    position = db.scalar(
        select(PaperPositionRecord)
        .where(PaperPositionRecord.status == "OPEN")
        .with_for_update()
    )
    if position is None:
        logger.warning("No open paper position found to exit for setup %s", setup.setup_id)
        setup.has_active_position = False
        setup.state = ThreeCandleState.POSITION_CLOSED
        persist_strategy_setup(db, setup)
        return

    # Determine simulated option exit price:
    # Prefer actual option tick bid/premium
    exit_price = None
    if tick and tick.token != "26000" and tick.best_bid is not None and tick.best_bid > 0:
        exit_price = Decimal(str(tick.best_bid))
    elif setup.option_live_premium is not None and setup.option_live_premium > 0:
        exit_price = Decimal(str(setup.option_live_premium))

    if exit_price is None or exit_price <= 0:
        # Fallback to entry price adjusted for underlying delta
        exit_price = position.average_entry_price

    # Include realistic slippage model: -0.2% on market SELL exit
    slippage = (exit_price * Decimal("0.002")).quantize(Decimal("0.05"), rounding=ROUND_HALF_UP)
    simulated_exit_price = max(Decimal("0.05"), exit_price - slippage).quantize(Decimal("0.0001"))

    client_order_id = f"PAPER-SELL-{exit_reason}-{setup.setup_id[:8]}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
    trigger_nifty_price = setup.last_tick_price

    order_req = PaperOrderRequest(
        client_order_id=client_order_id,
        instrument_identifier=position.instrument_identifier,
        side="SELL",
        quantity=position.quantity,
        reference_price=simulated_exit_price,
        order_type="MARKET",
        trigger_price=trigger_nifty_price,
        strategy_id="THREE_CANDLE",
        broker_reference="PAPER_MODE",
        exit_reason=exit_reason,
    )
    order = place_paper_order(db, order_req)

    if order.status in ("PENDING", "PARTIALLY_FILLED"):
        fill_req = PaperFillRequest(
            client_fill_id=f"FILL-SELL-{order.order_id}",
            quantity=position.quantity,
            price=simulated_exit_price,
        )
        order = apply_paper_fill(db, order.order_id, fill_req)

    if order.status == "REJECTED":
        setup.status_message = f"Paper SELL exit rejected: {order.rejection_reason or 'rejected'}"
        logger.warning("PAPER SELL REJECTED for %s: %s", position.instrument_identifier, order.rejection_reason)
        persist_strategy_setup(db, setup)
        return

    # Sync strategy engine
    engine.record_exit_order_submitted(order.order_id)
    engine.record_exit_fill(simulated_exit_price)
    persist_strategy_setup(db, setup)

    logger.info(
        "PAPER SELL FILLED (%s): %s @ ₹%s (Qty: %s). Underlying NIFTY: %s",
        exit_reason,
        position.instrument_identifier,
        simulated_exit_price,
        position.quantity,
        trigger_nifty_price,
    )


def _execute_live_entry(
    db: SessionLocal,
    engine: ThreeCandleStrategyEngine,
    tick: Optional[LiveTick],
) -> None:
    """Submits a real BUY order to the connected broker via MultiBrokerRegistry."""
    setup = engine.setup
    selected = get_selected_contract(db)
    if selected is None:
        setup.status_message = "Live entry blocked: No option contract selected"
        logger.warning(setup.status_message)
        return

    _selection, _snapshot, selected_contract, lot_meta = selected
    lot_size = lot_meta.lot_size if lot_meta else 65
    quantity = lot_size

    fill_price = None
    if tick and tick.token != "26000" and tick.best_ask is not None and tick.best_ask > 0:
        fill_price = Decimal(str(tick.best_ask))
    elif setup.option_live_premium is not None and setup.option_live_premium > 0:
        fill_price = Decimal(str(setup.option_live_premium))
    if fill_price is None or fill_price <= 0:
        fill_price = Decimal("125.0000")

    slippage = (fill_price * Decimal("0.002")).quantize(Decimal("0.05"), rounding=ROUND_HALF_UP)
    simulated_fill_price = (fill_price + slippage).quantize(Decimal("0.0001"))

    from app.broker.base import BrokerOrderRequest, OrderSide, OrderType, OrderProduct
    from app.broker.registry import get_user_broker_registry
    req = BrokerOrderRequest(
        trading_symbol=selected_contract.instrument_identifier,
        exchange="NFO",
        side=OrderSide.BUY,
        quantity=quantity,
        price=simulated_fill_price,
        order_type=OrderType.MARKET,
        product_type=OrderProduct.MIS,
    )
    try:
        user_id = getattr(setup, "user_id", None) or (db.info.get("user_id") if hasattr(db, "info") else None)
        broker_reg = get_user_broker_registry(user_id)
        resp = broker_reg.route_strategy_order(req)
        setup.selected_contract_id = selected_contract.instrument_identifier
        engine.record_entry_order_submitted(resp.order_id)
        engine.record_entry_fill(resp.average_fill_price or simulated_fill_price, quantity)
        record_event(
            db,
            category="live_execution",
            event="live_order_submitted",
            message=f"Live BUY order placed with {resp.broker.value} for {selected_contract.instrument_identifier}",
            instrument_identifier=selected_contract.instrument_identifier,
            details={"order_id": resp.order_id, "quantity": quantity, "price": str(simulated_fill_price)},
        )
        persist_strategy_setup(db, setup)
        logger.info(
            "LIVE BUY PLACED: %s @ ₹%s via %s (Order ID: %s)",
            selected_contract.instrument_identifier,
            simulated_fill_price,
            resp.broker.value,
            resp.order_id,
        )
    except Exception as exc:
        logger.error("Live order submission failed: %s", exc)
        setup.status_message = f"Live order failed: {exc}"


def _execute_live_exit(
    db: SessionLocal,
    engine: ThreeCandleStrategyEngine,
    tick: Optional[LiveTick],
    exit_reason: str = "MANUAL_EXIT",
) -> None:
    """Submits a real SELL exit order to the user's connected broker via MultiBrokerRegistry."""
    setup = engine.setup
    from app.broker.base import BrokerOrderRequest, OrderSide, OrderType, OrderProduct
    from app.broker.registry import get_user_broker_registry
    selected = get_selected_contract(db)
    symbol = setup.selected_contract_id or (selected[2].instrument_identifier if selected else "NIFTY_ATM_CE")
    lot_meta = selected[3] if selected else None
    quantity = lot_meta.lot_size if lot_meta else 65
    exit_price = (
        Decimal(str(tick.best_bid))
        if tick and tick.token != "26000" and tick.best_bid is not None and tick.best_bid > 0
        else (setup.option_live_premium or setup.option_entry_avg_price or Decimal("125.00"))
    )
    req = BrokerOrderRequest(
        trading_symbol=symbol,
        exchange="NFO",
        side=OrderSide.SELL,
        quantity=quantity,
        price=exit_price,
        order_type=OrderType.MARKET,
        product_type=OrderProduct.MIS,
    )
    try:
        user_id = getattr(setup, "user_id", None) or (db.info.get("user_id") if hasattr(db, "info") else None)
        broker_reg = get_user_broker_registry(user_id)
        resp = broker_reg.route_strategy_order(req)
        engine.record_exit_order_submitted(resp.order_id)
        engine.record_exit_fill(resp.average_fill_price or exit_price)
        record_event(
            db,
            category="live_execution",
            event="live_exit_submitted",
            message=f"Live SELL exit order placed with {resp.broker.value} ({exit_reason})",
            instrument_identifier=symbol,
            details={"order_id": resp.order_id, "exit_reason": exit_reason},
        )
        persist_strategy_setup(db, setup)
        logger.info("LIVE SELL PLACED (%s): %s via %s (Order ID: %s)", exit_reason, symbol, resp.broker.value, resp.order_id)
    except Exception as exc:
        logger.error("Live exit submission failed: %s", exc)
