from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.broker.base import BrokerType
from app.broker.crypto import encrypt_broker_session
from app.broker import proxy as broker_proxy
from app.broker import proxy_store
from app.broker.models import BrokerAccountConfigRecord
from app.broker.registry import get_user_broker_registry, multi_broker_registry
from app.db import get_db

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/brokers", tags=["multi-broker"])


class BrokerConnectRequest(BaseModel):
    api_key: str = Field(..., description="Broker API Key / App Key")
    client_code: str = Field("", description="Client Code / User ID")
    password: str = Field("", description="Password or PIN if required")
    totp: str = Field("", description="6-digit TOTP token if required")
    api_secret: str = Field("", description="API Secret for Zerodha Kite")
    request_token: str = Field("", description="Request token from OAuth redirect for Zerodha Kite")
    # Optional (Angel One): the user's VPS proxy with the static IP registered in SmartAPI.
    proxy_host: str = Field("", description="Proxy VPS static IP (Angel One)")
    proxy_port: str = Field("", description="Proxy port, e.g. 8888")
    proxy_username: str = Field("", description="Proxy username")
    proxy_password: str = Field("", description="Proxy password")


class ProxyTestRequest(BaseModel):
    proxy_host: str = ""
    proxy_port: str = ""
    proxy_username: str = ""
    proxy_password: str = ""


class SetActiveBrokerRequest(BaseModel):
    broker: BrokerType


class EnableLiveTradingRequest(BaseModel):
    confirmation: bool = False


# -------------------------------------------------------------
# Multi-Broker Registry Endpoints (Strictly User-Scoped)
# -------------------------------------------------------------

def _summary(registry, db: Session) -> dict[str, Any]:
    """Broker summary; in LIVE mode the connected Angel One card shows the real demat figures.

    The adapter's own funds are a placeholder, so in live mode they are replaced with Angel One's
    getRMS / position / order book data, or left empty (never a made-up amount) if unavailable.
    """
    summary = registry.get_summary()
    if not summary.get("live_trading_enabled"):
        return summary
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    for card in summary.get("brokers", []):
        if card.get("broker") != BrokerType.ANGEL_ONE.value or not card.get("connected"):
            continue
        try:
            from app.live_account.service import live_broker_card

            live = live_broker_card(user_id, db)
            card.update(
                available_funds=live["available_funds"],
                used_margin=live["used_margin"],
                positions_count=live["positions_count"],
                orders_count=live["orders_count"],
            )
        except Exception as exc:
            card.update(available_funds=None, used_margin=None)
            card["message"] = f"LIVE FUNDS UNAVAILABLE · {exc}"[:200]
    return summary


def _refuse_with_real_position(user_id: Optional[str], action: str, force: bool) -> None:
    """Leaving LIVE while the algo holds a real position would leave it without SL / target."""
    from app.execution.live_state import real_exposure

    symbols = real_exposure(user_id)
    if symbols and not force:
        raise HTTPException(status_code=409, detail=(
            f"REAL position open: {', '.join(symbols)}. {action} would leave it without SL / target. "
            "Close it first (Emergency Stop sells it), then try again."))


def _cancel_waiting_live_orders(user_id: Optional[str], action: str, force: bool) -> None:
    """Cancel BUYs resting at the exchange before LIVE goes off, so none can fill afterwards."""
    if not user_id:
        return
    from app.execution import live_resting

    try:
        live_resting.suspend(user_id)
    except Exception as exc:
        logger.error("Resting LIVE orders of %s could not be cancelled: %s", user_id, exc)
    try:
        _refuse_with_real_position(user_id, action, force)  # one may have filled meanwhile
    except HTTPException:
        live_resting.unsuspend(user_id)  # LIVE stays on
        raise


@router.get("/summary")
def get_multi_broker_summary(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Retrieve connection and status summary for Angel One, Zerodha, and Motilal Oswal for the authenticated user."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    return _summary(registry, db)


@router.put("/active")
def set_active_broker(body: SetActiveBrokerRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Select the active execution broker for the authenticated user."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    if body.broker != registry.selected_broker:
        _refuse_with_real_position(user_id, "Changing the broker", force=False)
        if registry.is_live_trading_enabled():
            raise HTTPException(status_code=409, detail="LIVE mode works with Angel One only. Switch to PAPER first.")
    try:
        res = registry.set_selected_broker(body.broker)
        # Persist active route preference in DB (ensure only 1 broker is active route for this user)
        if user_id:
            all_cfgs = list(db.scalars(select(BrokerAccountConfigRecord)))
            target_cfg = None
            for existing in all_cfgs:
                if existing.broker == body.broker.value:
                    existing.is_active_route = True
                    target_cfg = existing
                elif existing.is_active_route:
                    existing.is_active_route = False
            if target_cfg is None:
                db.add(BrokerAccountConfigRecord(
                    user_id=user_id,
                    broker=body.broker.value,
                    is_active_route=True,
                ))
            db.commit()
        return {**res, "summary": _summary(registry, db)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.put("/live/enable")
def enable_live_trading(
    body: EnableLiveTradingRequest | None = None,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Enable LIVE trading for the authenticated user's selected broker."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    req = body or EnableLiveTradingRequest(confirmation=False)
    if not req.confirmation:
        raise HTTPException(status_code=409, detail="Explicit user confirmation flag required to enable live trading.")
    try:
        res = registry.enable_live_trading(confirmation=req.confirmation)
        if user_id:
            from app.execution import live_resting

            live_resting.unsuspend(user_id)
            active_b = registry.selected_broker.value
            cfg = db.scalar(select(BrokerAccountConfigRecord).where(BrokerAccountConfigRecord.broker == active_b))
            if cfg:
                cfg.execution_mode = "LIVE"
                cfg.live_trading_enabled = True
                # Orders go to this broker: save the route too, so a restart restores LIVE on it.
                for other in db.scalars(select(BrokerAccountConfigRecord)):
                    other.is_active_route = other.broker == active_b
                db.commit()
        return {**res, "summary": _summary(registry, db)}
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.put("/live/disable")
def disable_live_trading(
    include_summary: bool = False,
    force: bool = False,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Revert authenticated user's execution mode back to safe PAPER trading."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    _refuse_with_real_position(user_id, "Switching to PAPER", force)
    if registry.is_live_trading_enabled():
        _cancel_waiting_live_orders(user_id, "Switching to PAPER", force)
    res = registry.disable_live_trading()
    if user_id:
        active_b = registry.selected_broker.value
        cfg = db.scalar(select(BrokerAccountConfigRecord).where(BrokerAccountConfigRecord.broker == active_b))
        if cfg:
            cfg.execution_mode = "PAPER"
            cfg.live_trading_enabled = False
            db.commit()
    return {**res, "summary": _summary(registry, db)} if include_summary else res


# -------------------------------------------------------------
# Individual Broker Adapter Endpoints (Strictly User-Scoped)
# -------------------------------------------------------------

@router.post("/{broker_type}/connect")
def connect_broker(
    broker_type: BrokerType,
    body: BrokerConnectRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Authenticate and connect to a specific broker for the authenticated user."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    try:
        adapter = registry.get_adapter(broker_type)
        proxy_cfg = None
        if broker_type == BrokerType.ANGEL_ONE:
            try:
                proxy_cfg = broker_proxy.normalize_proxy(
                    body.proxy_host, body.proxy_port, body.proxy_username, body.proxy_password
                )
            except broker_proxy.ProxyConfigError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            if user_id:
                if proxy_cfg is not None:
                    # Proxy typed in the connect form: also keep it in the user's saved proxy.
                    proxy_store.save_proxy(db, user_id, proxy_cfg)
                else:
                    # Nothing typed: use the proxy saved in the Static IP Proxy section.
                    proxy_cfg = proxy_store.load_proxy(db, user_id)
        credentials = {
            "api_key": body.api_key,
            "client_code": body.client_code,
            "client_id": body.client_code,
            "user_id": body.client_code,
            "password": body.password,
            "totp": body.totp,
            "api_secret": body.api_secret,
            "request_token": body.request_token,
        }
        if broker_type == BrokerType.ANGEL_ONE:
            credentials["proxy"] = proxy_cfg
        result = adapter.authenticate(credentials)
        if not result.success:
            raise HTTPException(status_code=400, detail=result.message)

        # Persist connection state & encrypted tokens for this user (stays connected until manually disconnected)
        if user_id:
            masked_key = f"{body.api_key[:4]}...{body.api_key[-4:]}" if len(body.api_key) > 8 else "****"
            cfg = db.scalar(select(BrokerAccountConfigRecord).where(BrokerAccountConfigRecord.broker == broker_type.value))
            client_code_val = getattr(result, "account_id_masked", None) or body.client_code
            export_fn = getattr(adapter, "export_session_state", None)
            encrypted_blob = encrypt_broker_session(export_fn()) if callable(export_fn) else None
            if cfg is None:
                cfg = BrokerAccountConfigRecord(
                    user_id=user_id,
                    broker=broker_type.value,
                    client_code=client_code_val,
                    api_key_masked=masked_key,
                    connected=True,
                    token_expiry=result.token_expiry,
                    encrypted_session_json=encrypted_blob,
                )
                db.add(cfg)
            else:
                cfg.client_code = client_code_val
                cfg.api_key_masked = masked_key
                cfg.connected = True
                cfg.token_expiry = result.token_expiry
                cfg.encrypted_session_json = encrypted_blob
            db.commit()

        if broker_type == BrokerType.ANGEL_ONE and result.success:
            try:
                from app.market_data.routes import start_angel_one_feed_from_broker
                feed_res = start_angel_one_feed_from_broker(user_id=user_id, adapter=adapter)
                logger.info("Auto-started Angel One feed on connect: %s", feed_res)
            except Exception as exc:
                logger.warning("Could not auto-start Angel One feed: %s", exc)
        return {**result.model_dump(), "summary": _summary(registry, db)}
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Unsupported broker: {broker_type}")


def _keep_saved_password(db: Session, user_id: Optional[str], body: "ProxyTestRequest") -> "ProxyTestRequest":
    """An empty password field means "keep the saved one" (the page never receives it)."""
    if body.proxy_password or not body.proxy_username:
        return body
    saved = proxy_store.load_proxy(db, user_id)
    if saved and saved.get("username") == body.proxy_username.strip() and saved.get("password"):
        return body.model_copy(update={"proxy_password": saved["password"]})
    return body


def _apply_proxy_to_connected_angel(db: Session, user_id: Optional[str], cfg: Optional[dict[str, Any]]) -> None:
    """Use the new proxy right away on a connected Angel One session, and keep its saved session in step."""
    if not user_id:
        return
    registry = get_user_broker_registry(user_id, db=db)
    adapter = registry.get_adapter(BrokerType.ANGEL_ONE)
    if hasattr(adapter, "set_proxy"):
        adapter.set_proxy(cfg)
    if not getattr(adapter, "_connected", False):
        return
    row = db.scalar(select(BrokerAccountConfigRecord).where(BrokerAccountConfigRecord.broker == BrokerType.ANGEL_ONE.value))
    export_fn = getattr(adapter, "export_session_state", None)
    if row is not None and row.connected and callable(export_fn):
        row.encrypted_session_json = encrypt_broker_session(export_fn())
        db.commit()


@router.get("/proxy")
def get_saved_proxy(db: Session = Depends(get_db)) -> dict[str, Any]:
    """The user's saved Static IP Proxy (the password itself is never returned)."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    return proxy_store.public_view(proxy_store.load_proxy(db, user_id))


@router.put("/proxy")
def save_proxy_settings(body: ProxyTestRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Save the Static IP Proxy once; every broker connect uses it, and Disconnect keeps it."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    if not user_id:
        raise HTTPException(status_code=401, detail="Sign in to save a proxy.")
    body = _keep_saved_password(db, user_id, body)
    try:
        cfg = broker_proxy.normalize_proxy(body.proxy_host, body.proxy_port, body.proxy_username, body.proxy_password)
    except broker_proxy.ProxyConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if cfg is None:
        raise HTTPException(status_code=400, detail="Enter Proxy IP and Proxy Port to save.")
    proxy_store.save_proxy(db, user_id, cfg)
    _apply_proxy_to_connected_angel(db, user_id, cfg)
    return {**proxy_store.public_view(cfg), "message": f"Static IP Proxy saved ({cfg['host']}:{cfg['port']})."}


@router.delete("/proxy")
def delete_proxy_settings(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Remove the saved proxy: broker calls go direct again."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    if not user_id:
        raise HTTPException(status_code=401, detail="Sign in to remove a proxy.")
    proxy_store.delete_proxy(db, user_id)
    _apply_proxy_to_connected_angel(db, user_id, None)
    return {**proxy_store.public_view(None), "message": "Static IP Proxy removed."}


@router.post("/angel_one/proxy-test")
def test_angel_one_proxy(body: ProxyTestRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Check a proxy: one request through it, reporting the IP Angel One will see. Empty fields
    test the saved proxy."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    if not body.proxy_host and not body.proxy_port:
        cfg = proxy_store.load_proxy(db, user_id)
        if cfg is None:
            raise HTTPException(status_code=400, detail="Enter Proxy IP and Proxy Port to test.")
        return broker_proxy.check_proxy(cfg)
    body = _keep_saved_password(db, user_id, body)
    try:
        cfg = broker_proxy.normalize_proxy(body.proxy_host, body.proxy_port, body.proxy_username, body.proxy_password)
    except broker_proxy.ProxyConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if cfg is None:
        raise HTTPException(status_code=400, detail="Enter Proxy IP and Proxy Port to test.")
    return broker_proxy.check_proxy(cfg)


@router.post("/{broker_type}/disconnect")
def disconnect_broker(broker_type: BrokerType, force: bool = False, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Disconnect and invalidate session for a broker for the authenticated user."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    if registry.selected_broker == broker_type:
        _refuse_with_real_position(user_id, "Disconnecting", force)
        if registry.is_live_trading_enabled():
            _cancel_waiting_live_orders(user_id, "Disconnecting", force)
    try:
        adapter = registry.get_adapter(broker_type)
        adapter.disconnect()
        if registry.selected_broker == broker_type and registry.is_live_trading_enabled():
            registry.disable_live_trading()

        # Update persisted DB config (explicit manual disconnect clears saved session)
        if user_id:
            cfg = db.scalar(select(BrokerAccountConfigRecord).where(BrokerAccountConfigRecord.broker == broker_type.value))
            if cfg:
                cfg.connected = False
                cfg.token_expiry = None
                cfg.encrypted_session_json = None
                cfg.live_trading_enabled = False
                cfg.execution_mode = "PAPER"
                db.commit()

        if broker_type == BrokerType.ANGEL_ONE:
            try:
                from app.market_data.routes import release_feed

                release_feed(user_id, getattr(adapter, "_client_code", None))
            except Exception:
                pass
        return {
            "broker": broker_type.value,
            "disconnected": True,
            "message": f"{adapter.display_name} disconnected.",
            "summary": _summary(registry, db),
        }
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Unsupported broker: {broker_type}")


@router.post("/{broker_type}/test-connection")
def test_broker_connection(broker_type: BrokerType, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Test API connection and handshake with broker for the authenticated user."""
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    try:
        adapter = registry.get_adapter(broker_type)
        return adapter.test_connection()
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Unsupported broker: {broker_type}")


@router.get("/{broker_type}/profile")
def get_broker_profile(broker_type: BrokerType, db: Session = Depends(get_db)) -> dict[str, Any]:
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    try:
        adapter = registry.get_adapter(broker_type)
        return adapter.get_profile().model_dump()
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


@router.get("/{broker_type}/funds")
def get_broker_funds(broker_type: BrokerType, db: Session = Depends(get_db)) -> dict[str, Any]:
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    try:
        adapter = registry.get_adapter(broker_type)
        if broker_type == BrokerType.ANGEL_ONE and registry.is_live_trading_enabled():
            # LIVE: the demat's real funds, never the adapter's paper placeholder.
            from app.live_account.service import LiveAccountError, live_broker_card

            try:
                card = live_broker_card(user_id, db)
            except LiveAccountError as exc:
                raise HTTPException(status_code=409, detail=str(exc))
            if card["available_funds"] is None:
                raise HTTPException(status_code=409, detail=card["funds_message"] or "Angel One funds are not available.")
            return {"broker": broker_type.value, "available_cash": card["available_funds"],
                    "used_margin": card["used_margin"], "currency": "INR"}
        return adapter.get_funds().model_dump()
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


@router.get("/{broker_type}/positions")
def get_broker_positions(broker_type: BrokerType, db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    try:
        adapter = registry.get_adapter(broker_type)
        return [p.model_dump() for p in adapter.get_positions()]
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


@router.get("/{broker_type}/orders")
def get_broker_orders(broker_type: BrokerType, db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    try:
        adapter = registry.get_adapter(broker_type)
        return [o.model_dump() for o in adapter.get_orders()]
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


@router.get("/{broker_type}/trades")
def get_broker_trades(broker_type: BrokerType, db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    try:
        adapter = registry.get_adapter(broker_type)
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
def legacy_motilal_test_connection(db: Session = Depends(get_db)) -> dict[str, Any]:
    user_id = getattr(db, "info", {}).get("user_id") if hasattr(db, "info") else None
    registry = get_user_broker_registry(user_id, db=db)
    return registry.get_adapter(BrokerType.MOTILAL_OSWAL).test_connection()


@legacy_motilal_router.post("/live/enable")
def legacy_enable_live_trading() -> dict:
    raise HTTPException(
        status_code=409,
        detail="Live trading is disabled. Successful UAT reconciliation and a separate explicit authorization are required first.",
    )


@legacy_motilal_router.post("/live/disable")
def legacy_disable_live_trading() -> dict:
    return {"execution_mode": "PAPER", "live_trading_enabled": False}
