from __future__ import annotations

import logging
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import get_db

logger = logging.getLogger(__name__)

from app.broker.base import (
    BrokerFunds,
    BrokerOrderModifyRequest,
    BrokerOrderRequest,
    BrokerOrderResponse,
    BrokerPosition,
    BrokerProfile,
    BrokerTrade,
    BrokerType,
)
from app.broker.registry import multi_broker_registry

router = APIRouter(prefix="/api/v1/brokers", tags=["multi-broker"])


class BrokerConnectRequest(BaseModel):
    api_key: str = Field(..., description="Broker API Key / App Key")
    client_code: str = Field("", description="Client Code / User ID")
    password: str = Field("", description="Password or PIN if required")
    totp: str = Field("", description="6-digit TOTP token if required")
    api_secret: str = Field("", description="API Secret for Zerodha Kite")
    request_token: str = Field("", description="Request token from OAuth redirect for Zerodha Kite")


class SetActiveBrokerRequest(BaseModel):
    broker: BrokerType


class EnableLiveTradingRequest(BaseModel):
    confirmation: bool = False


# -------------------------------------------------------------
# Multi-Broker Registry Endpoints
# -------------------------------------------------------------

@router.get("/summary")
def get_multi_broker_summary() -> dict[str, Any]:
    """Retrieve connection and status summary for Angel One, Zerodha, and Motilal Oswal."""
    return multi_broker_registry.get_summary()


@router.put("/active")
def set_active_broker(body: SetActiveBrokerRequest) -> dict[str, Any]:
    """Select the active execution broker. Confirmed signals route ONLY to this broker."""
    try:
        return multi_broker_registry.set_selected_broker(body.broker)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.put("/live/enable")
def enable_live_trading(
    body: EnableLiveTradingRequest | None = None,
) -> dict[str, Any]:
    """Enable LIVE trading for the selected broker."""
    req = body or EnableLiveTradingRequest(confirmation=False)
    if not req.confirmation:
        raise HTTPException(status_code=409, detail="Explicit user confirmation flag required to enable live trading.")
    try:
        return multi_broker_registry.enable_live_trading(confirmation=req.confirmation)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.put("/live/disable")
def disable_live_trading() -> dict[str, Any]:
    """Revert execution mode back to safe PAPER trading."""
    return multi_broker_registry.disable_live_trading()


# -------------------------------------------------------------
# Individual Broker Adapter Endpoints
# -------------------------------------------------------------

@router.post("/{broker_type}/connect")
def connect_broker(broker_type: BrokerType, body: BrokerConnectRequest) -> dict[str, Any]:
    """Authenticate and connect to a specific broker."""
    try:
        adapter = multi_broker_registry.get_adapter(broker_type)
        credentials = {
            "api_key": body.api_key,
            "client_code": body.client_code or body.api_key,
            "client_id": body.client_code,
            "user_id": body.client_code,
            "password": body.password,
            "totp": body.totp,
            "api_secret": body.api_secret,
            "request_token": body.request_token,
        }
        result = adapter.authenticate(credentials)
        if not result.success:
            raise HTTPException(status_code=400, detail=result.message)
        if broker_type == BrokerType.ANGEL_ONE and result.success:
            try:
                from app.market_data.routes import start_angel_one_feed_from_broker
                feed_res = start_angel_one_feed_from_broker()
                logger.info("Auto-started Angel One feed on connect: %s", feed_res)
            except Exception as exc:
                logger.warning("Could not auto-start Angel One feed: %s", exc)
        return result.model_dump()
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Unsupported broker: {broker_type}")


@router.post("/{broker_type}/disconnect")
def disconnect_broker(broker_type: BrokerType) -> dict[str, Any]:
    """Disconnect and invalidate session for a broker."""
    try:
        adapter = multi_broker_registry.get_adapter(broker_type)
        adapter.disconnect()
        if broker_type == BrokerType.ANGEL_ONE:
            try:
                from app.market_data.angel_one_feed import angel_one_feed
                angel_one_feed.stop()
            except Exception:
                pass
        return {"broker": broker_type.value, "disconnected": True, "message": f"{adapter.display_name} disconnected."}
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Unsupported broker: {broker_type}")


@router.post("/{broker_type}/test-connection")
def test_broker_connection(broker_type: BrokerType) -> dict[str, Any]:
    """Test API connection and handshake with broker."""
    try:
        adapter = multi_broker_registry.get_adapter(broker_type)
        return adapter.test_connection()
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Unsupported broker: {broker_type}")


@router.get("/{broker_type}/profile")
def get_broker_profile(broker_type: BrokerType) -> dict[str, Any]:
    try:
        adapter = multi_broker_registry.get_adapter(broker_type)
        return adapter.get_profile().model_dump()
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


@router.get("/{broker_type}/funds")
def get_broker_funds(broker_type: BrokerType) -> dict[str, Any]:
    try:
        adapter = multi_broker_registry.get_adapter(broker_type)
        return adapter.get_funds().model_dump()
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


@router.get("/{broker_type}/positions")
def get_broker_positions(broker_type: BrokerType) -> list[dict[str, Any]]:
    try:
        adapter = multi_broker_registry.get_adapter(broker_type)
        return [p.model_dump() for p in adapter.get_positions()]
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


@router.get("/{broker_type}/orders")
def get_broker_orders(broker_type: BrokerType) -> list[dict[str, Any]]:
    try:
        adapter = multi_broker_registry.get_adapter(broker_type)
        return [o.model_dump() for o in adapter.get_orders()]
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


@router.get("/{broker_type}/trades")
def get_broker_trades(broker_type: BrokerType) -> list[dict[str, Any]]:
    try:
        adapter = multi_broker_registry.get_adapter(broker_type)
        return [t.model_dump() for t in adapter.get_trade_book()]
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


# -------------------------------------------------------------
# Backward-Compatibility Route for Motilal Oswal (/api/v1/broker/motilal/...)
# -------------------------------------------------------------
legacy_motilal_router = APIRouter(prefix="/api/v1/broker/motilal", tags=["broker-legacy"])


def broker_readiness() -> dict:
    return {
        "provider": "Motilal Oswal",
        "connected": False,
        "account_id_masked": None,
        "execution_mode": "PAPER",
        "live_trading_enabled": False,
        "available_funds": None,
        "used_margin": None,
        "positions": None,
        "holdings": None,
        "orders": None,
        "live_order_calls_enabled": False,
        "blockers": [
            "The public API reference documents legacy token authentication, while the official FAQ requires OAuth from 1 April 2026; the current OAuth flow and required headers are not specified in the public reference.",
            "No account-specific MO API app credentials, OAuth configuration, UAT account, or broker connection is configured in this project.",
            "MO API order placement requires a registered static source IP; registration for this deployment is not verified.",
            "No sandbox/UAT authentication and order reconciliation run has been completed.",
        ],
        "message": "BROKER NOT CONNECTED · LIVE TRADING DISABLED",
    }


@legacy_motilal_router.get("/status")
def legacy_motilal_status() -> dict[str, Any]:
    return broker_readiness()


@legacy_motilal_router.post("/connect")
def connect() -> dict:
    raise HTTPException(
        status_code=409,
        detail="Broker connection is unavailable until Motilal Oswal provides the current OAuth flow and the app is configured for UAT. No credentials were submitted or stored.",
    )


@legacy_motilal_router.post("/test-connection")
def legacy_motilal_test_connection() -> dict[str, Any]:
    return multi_broker_registry.get_adapter(BrokerType.MOTILAL_OSWAL).test_connection()


@legacy_motilal_router.post("/live/enable")
def legacy_enable_live_trading() -> dict:
    raise HTTPException(
        status_code=409,
        detail="Live trading is disabled. Successful UAT reconciliation and a separate explicit authorization are required first.",
    )


@legacy_motilal_router.post("/live/disable")
def legacy_disable_live_trading() -> dict:
    return {"execution_mode": "PAPER", "live_trading_enabled": False}
