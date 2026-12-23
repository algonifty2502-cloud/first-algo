from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import db as app_db
from app.broker.angel_one import AngelOneAdapter
from app.broker.base import (
    BrokerAdapter,
    BrokerAuthResult,
    BrokerConnectionStatus,
    BrokerFunds,
    BrokerOrderRequest,
    BrokerOrderResponse,
    BrokerPosition,
    BrokerProfile,
    BrokerTrade,
    BrokerType,
    ExecutionMode,
)
from app.broker.crypto import decrypt_broker_session
from app.broker.models import BrokerAccountConfigRecord
from app.broker.motilal_oswal import MotilalOswalAdapter
from app.broker.zerodha import ZerodhaKiteAdapter

logger = logging.getLogger(__name__)


class MultiBrokerRegistry:
    """
    Central Multi-Broker Manager & Order Router.
    - Manages individual broker adapters (Angel One, Zerodha Kite, Motilal Oswal).
    - Maintains user's selected active execution broker.
    - Routes incoming trading strategy signals strictly to the selected broker only (NO broadcasting).
    - Enforces fail-closed PAPER mode by default; live execution requires explicit dual authorization.
    - Enforces single open position protection across brokers.
    """

    def __init__(self, sandbox: bool = True) -> None:
        self._sandbox = sandbox
        self._adapters: dict[BrokerType, BrokerAdapter] = {
            BrokerType.ANGEL_ONE: AngelOneAdapter(sandbox=sandbox),
            BrokerType.ZERODHA: ZerodhaKiteAdapter(sandbox=sandbox),
            BrokerType.MOTILAL_OSWAL: MotilalOswalAdapter(sandbox=sandbox),
        }
        # Default active execution broker
        self._selected_broker: BrokerType = BrokerType.ANGEL_ONE
        self._execution_mode: ExecutionMode = ExecutionMode.PAPER
        self._live_trading_enabled: bool = False
        # True for a stand-in while the saved broker rows cannot be read from the database.
        self.restore_failed: bool = False

    @property
    def selected_broker(self) -> BrokerType:
        return self._selected_broker

    def get_selected_broker(self) -> BrokerType:
        return self._selected_broker

    @property
    def execution_mode(self) -> ExecutionMode:
        return self._execution_mode

    def get_execution_mode(self) -> ExecutionMode:
        return self._execution_mode

    @property
    def live_trading_enabled(self) -> bool:
        return self._live_trading_enabled

    def is_live_trading_enabled(self) -> bool:
        return self._live_trading_enabled

    def get_adapter(self, broker_type: BrokerType) -> BrokerAdapter:
        adapter = self._adapters.get(broker_type)
        if not adapter:
            raise KeyError(f"Unsupported broker: {broker_type}")
        return adapter

    def set_selected_broker(self, broker_type: BrokerType) -> dict[str, Any]:
        """Select one active execution broker. Strategy orders route ONLY here."""
        if broker_type not in self._adapters:
            raise ValueError(f"Unknown broker type: {broker_type}")
        self._selected_broker = broker_type
        logger.info("Active execution broker set to: %s", broker_type.value)
        return {
            "selected_broker": self._selected_broker.value,
            "display_name": self._adapters[broker_type].display_name,
            "message": f"Strategy order execution will route strictly to {self._adapters[broker_type].display_name}.",
        }

    def enable_live_trading(self, confirmation: bool = False) -> dict[str, Any]:
        """
        Enables LIVE trading mode.
        Strict guardrail: Requires explicit confirmation and active connected broker.
        """
        if not confirmation:
            raise ValueError("Explicit user confirmation flag required to enable live trading.")

        active_adapter = self.get_adapter(self._selected_broker)
        status = active_adapter.get_status(is_selected=True)
        if not status.connected:
            raise ValueError(f"Cannot enable live trading: Active broker {active_adapter.display_name} is not connected.")
        if not hasattr(active_adapter, "can_place_real_orders"):
            raise ValueError(f"LIVE orders are only available through Angel One, not {active_adapter.display_name}.")
        if not active_adapter.can_place_real_orders:
            raise ValueError("Angel One is connected without a live login: connect it with PIN and TOTP first.")

        self._execution_mode = ExecutionMode.LIVE
        self._live_trading_enabled = True
        logger.warning("LIVE TRADING ENABLED for %s", self._selected_broker.value)
        return {
            "execution_mode": self._execution_mode.value,
            "live_trading_enabled": True,
            "active_broker": self._selected_broker.value,
            "message": f"CAUTION: Live execution enabled for {active_adapter.display_name}.",
        }

    def disable_live_trading(self) -> dict[str, Any]:
        """Reverts execution mode to PAPER only."""
        self._execution_mode = ExecutionMode.PAPER
        self._live_trading_enabled = False
        logger.info("Reverted to PAPER execution mode.")
        return {
            "execution_mode": "PAPER",
            "live_trading_enabled": False,
        }

    def get_summary(self) -> dict[str, Any]:
        """Summary of all 3 brokers for the Multi-Broker Dashboard."""
        statuses = []
        for broker_type, adapter in self._adapters.items():
            is_selected = broker_type == self._selected_broker
            st = adapter.get_status(is_selected=is_selected)
            # Override execution mode in status
            st.execution_mode = self._execution_mode.value
            st.live_trading_enabled = self._live_trading_enabled
            statuses.append(st.model_dump(mode="json"))

        return {
            "selected_broker": self._selected_broker.value,
            "execution_mode": self._execution_mode.value,
            "live_trading_enabled": self._live_trading_enabled,
            "brokers": statuses,
        }

    @staticmethod
    def _option_side(symbol: str) -> str:
        return "PE" if symbol.strip().upper().endswith("PE") else "CE"

    def route_strategy_order(self, order: BrokerOrderRequest) -> BrokerOrderResponse:
        """
        Core Order Routing Rule:
        - Route ONLY to the selected broker.
        - Enforce one-open-position rule across system.
        - Respect PAPER vs LIVE mode.
        """
        active_adapter = self.get_adapter(self._selected_broker)
        status = active_adapter.get_status(is_selected=True)

        if not status.connected:
            raise PermissionError(f"Selected execution broker {active_adapter.display_name} is not connected.")

        # Single Open Position Check per option side (CE vs PE) across connected broker adapters
        if order.side.value == "BUY":
            target_side = self._option_side(order.trading_symbol)
            for b_adapter in self._adapters.values():
                if not b_adapter.get_status().connected:
                    continue
                open_positions = [
                    p
                    for p in b_adapter.get_positions()
                    if p.quantity > 0 and self._option_side(p.trading_symbol) == target_side
                ]
                if open_positions:
                    raise ValueError(
                        f"One-open-position rule violated: Already hold open position in {open_positions[0].trading_symbol}."
                    )

        is_live = self._execution_mode == ExecutionMode.LIVE and self._live_trading_enabled
        if is_live:
            # Two backends on one database (laptop + server, or old + new deploy) must never both trade.
            from app.execution.live_lease import live_lease

            if not live_lease.ensure_owner():
                raise PermissionError(
                    f"Another server is handling LIVE orders ({live_lease.holder or 'unknown'}); order NOT placed from here."
                )

        logger.info(
            "Routing %s %d %s to %s (Mode: %s)",
            order.side.value,
            order.quantity,
            order.trading_symbol,
            self._selected_broker.value,
            "LIVE" if is_live else "PAPER",
        )
        return active_adapter.place_order(order, is_live=is_live)


# Global MultiBrokerRegistry fallback instance (for backward compatibility in tests)
multi_broker_registry = MultiBrokerRegistry(sandbox=True)

# User-scoped MultiBrokerRegistry instances for strict multi-user isolation
_user_broker_registries: dict[str, MultiBrokerRegistry] = {}
_REGISTRY_LOCK = threading.RLock()
# Users whose saved broker rows could not be read: (when, stand-in registry). Tried again shortly.
_RESTORE_FAILED: dict[str, tuple[float, MultiBrokerRegistry]] = {}
_RESTORE_RETRY_SECONDS = 2.0


class BrokerStateUnknown(RuntimeError):
    """The database could not say whether this user trades PAPER or LIVE; nothing may be executed."""


def _apply_saved_proxy(session: Session, user_id: str, adapter: Any) -> None:
    """The user's saved Static IP Proxy wins over the one inside the broker session. A session
    proxy from before the Static IP Proxy section existed is adopted into it once."""
    try:
        from app.broker import proxy_store

        saved = proxy_store.load_proxy(session, user_id)
        if saved is not None:
            adapter.set_proxy(saved)
        elif getattr(adapter, "_proxy", None) and not proxy_store.has_saved_record(session, user_id):
            proxy_store.save_proxy(session, user_id, adapter._proxy)
    except Exception as exc:
        logger.debug("Could not apply saved proxy for %s: %s", user_id, exc)


def _restore_registry_from_db(
    user_id: str,
    reg: MultiBrokerRegistry,
    db: Optional[Session] = None,
) -> bool:
    """Restore persisted broker connections, tokens, and route/live flags for this user.
    False when the database could not be read (the caller must not trust the PAPER default)."""
    own_session = db is None
    session = db
    if own_session:
        try:
            session = app_db.SessionLocal()
            session.info["user_id"] = user_id
        except Exception as exc:
            logger.warning("Could not open session to restore broker registry for %s: %s", user_id, exc)
            return False

    assert session is not None
    try:
        rows = list(
            session.scalars(
                select(BrokerAccountConfigRecord).where(BrokerAccountConfigRecord.user_id == user_id)
            )
        )
        if not rows:
            return True

        selected_cfg: Optional[BrokerAccountConfigRecord] = None
        for row in rows:
            try:
                btype = BrokerType(row.broker)
            except ValueError:
                continue

            if row.is_active_route:
                reg._selected_broker = btype
                selected_cfg = row

            if row.connected:
                adapter = reg.get_adapter(btype)
                state = decrypt_broker_session(row.encrypted_session_json) or {
                    "connected": True,
                    "client_code": row.client_code,
                    "client_id": row.client_code,
                    "user_id": row.client_code,
                    "token_expiry": row.token_expiry,
                }
                restore_fn = getattr(adapter, "restore_session_state", None)
                restored = bool(restore_fn(state)) if callable(restore_fn) else False
                if restored and btype == BrokerType.ANGEL_ONE:
                    _apply_saved_proxy(session, user_id, adapter)
                if restored and btype == BrokerType.ANGEL_ONE and state.get("live_authenticated"):
                    try:
                        from app.market_data.routes import start_angel_one_feed_from_broker
                        start_angel_one_feed_from_broker(user_id=user_id, adapter=adapter)
                    except Exception as feed_exc:
                        logger.debug("Could not auto-start Angel One feed on restore for %s: %s", user_id, feed_exc)

        if selected_cfg is None:
            # Connect and "Enable Live" never marked a route, so orders go to the default broker:
            # its own saved LIVE switch decides, exactly as it did before the restart.
            selected_cfg = next((r for r in rows if r.broker == reg._selected_broker.value), None)

        if (
            selected_cfg is not None
            and selected_cfg.connected
            and selected_cfg.live_trading_enabled
            and selected_cfg.execution_mode == "LIVE"
        ):
            if getattr(reg.get_adapter(reg._selected_broker), "can_place_real_orders", False):
                reg._execution_mode = ExecutionMode.LIVE
                reg._live_trading_enabled = True
        return True
    except Exception as exc:
        logger.warning("Broker registry restore failed for user %s: %s", user_id, exc)
        if session is not None:
            try:
                session.rollback()
            except Exception:
                pass
        # A brand-new database without the table has nothing saved; anything else is a real failure.
        return "no such table" in str(exc)
    finally:
        if own_session and session is not None:
            try:
                session.close()
            except Exception:
                pass


def _save_refreshed_session(user_id: str, adapter: Any) -> None:
    """Angel One issued new tokens: use them for the price feed too and keep them for a restart."""
    from app.broker.crypto import encrypt_broker_session
    from app.market_data.angel_one_feed import angel_one_feed

    if adapter._feed_token and angel_one_feed._client_code == adapter._client_code:
        angel_one_feed.configure(adapter._jwt_token, adapter._feed_token, adapter._api_key or "", adapter._client_code or "")
    with app_db.SessionLocal() as session:
        session.info["user_id"] = user_id
        row = session.scalar(select(BrokerAccountConfigRecord).where(
            BrokerAccountConfigRecord.user_id == user_id, BrokerAccountConfigRecord.broker == BrokerType.ANGEL_ONE.value))
        if row is not None and row.connected:
            row.encrypted_session_json = encrypt_broker_session(adapter.export_session_state())
            row.token_expiry = adapter._token_expiry
            session.commit()


def get_user_broker_registry(
    user_id: Optional[str] = None,
    db: Optional[Session] = None,
) -> MultiBrokerRegistry:
    """
    Retrieve or create an isolated MultiBrokerRegistry for the authenticated user.
    Restores persistent broker connections from the database when first loaded.
    Guarantees:
      - User X and User Y have completely independent broker connections, tokens, and execution modes.
      - Never shares broker sessions or live trading authorization across users.
    """
    if not user_id:
        return multi_broker_registry

    with _REGISTRY_LOCK:
        if user_id not in _user_broker_registries:
            failed = _RESTORE_FAILED.get(user_id)
            if failed is not None and time.monotonic() - failed[0] < _RESTORE_RETRY_SECONDS:
                return failed[1]
            reg = MultiBrokerRegistry(sandbox=True)
            if not _restore_registry_from_db(user_id, reg, db=db):
                # Never keep an empty registry: a LIVE user would silently turn PAPER.
                reg.restore_failed = True
                _RESTORE_FAILED[user_id] = (time.monotonic(), reg)
                return reg
            _RESTORE_FAILED.pop(user_id, None)
            angel = reg.get_adapter(BrokerType.ANGEL_ONE)
            angel.on_session_refreshed = lambda: _save_refreshed_session(user_id, angel)
            _user_broker_registries[user_id] = reg
            logger.info("Initialized isolated MultiBrokerRegistry for user %s", user_id)

        return _user_broker_registries[user_id]


def clear_user_broker_registry(user_id: str) -> None:
    """Disconnect and remove user's in-memory broker registry (explicit manual teardown/tests only)."""
    with _REGISTRY_LOCK:
        reg = _user_broker_registries.pop(user_id, None)
    if reg:
        for adapter in reg._adapters.values():
            try:
                adapter.disconnect()
            except Exception:
                pass
        logger.info("Cleared MultiBrokerRegistry for user %s", user_id)

