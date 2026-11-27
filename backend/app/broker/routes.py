from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/v1/broker/motilal", tags=["broker"])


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


@router.get("/status")
def status() -> dict:
    """Fail-closed status. Does not initiate authentication or make broker requests."""
    return broker_readiness()


@router.post("/connect")
def connect() -> dict:
    raise HTTPException(
        status_code=409,
        detail="Broker connection is unavailable until Motilal Oswal provides the current OAuth flow and the app is configured for UAT. No credentials were submitted or stored.",
    )


@router.post("/test-connection")
def test_connection() -> dict:
    raise HTTPException(status_code=409, detail="Cannot test connection: no supported MO OAuth session is configured.")


@router.post("/live/enable")
def enable_live_trading() -> dict:
    raise HTTPException(
        status_code=409,
        detail="Live trading is disabled. Successful UAT reconciliation and a separate explicit authorization are required first.",
    )


@router.post("/live/disable")
def disable_live_trading() -> dict:
    return {"execution_mode": "PAPER", "live_trading_enabled": False}
