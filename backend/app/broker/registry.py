from __future__ import annotations

import logging
from typing import Any, Optional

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


def get_user_broker_registry(user_id: Optional[str] = None) -> MultiBrokerRegistry:
    """
    Retrieve or create an isolated MultiBrokerRegistry for the authenticated user.
    Guarantees:
      - User X and User Y have completely independent broker connections, tokens, and execution modes.
      - Never shares broker sessions or live trading authorization across users.
    """
    if not user_id:
        return multi_broker_registry

    if user_id not in _user_broker_registries:
        _user_broker_registries[user_id] = MultiBrokerRegistry(sandbox=True)
        logger.info("Initialized isolated MultiBrokerRegistry for user %s", user_id)

    return _user_broker_registries[user_id]


def clear_user_broker_registry(user_id: str) -> None:
    """Disconnect and remove user's broker registry upon logout or session invalidation."""
    reg = _user_broker_registries.pop(user_id, None)
    if reg:
        for adapter in reg._adapters.values():
            try:
                adapter.disconnect()
            except Exception:
                pass
        logger.info("Cleared MultiBrokerRegistry for user %s", user_id)

