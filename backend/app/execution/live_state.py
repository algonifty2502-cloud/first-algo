"""Small, memory-only questions about LIVE trading, safe to ask from any thread or module."""
from __future__ import annotations

from typing import Any, Optional

# Order ids made by the paper ledger or by a simulated broker adapter. Anything else is a real
# broker order, so the position behind it exists in the demat.
_SIMULATED_ORDER_PREFIXES = ("PAPER", "AO_", "KITE_", "MO_", "AUTO-EXIT", "MANUAL-EXIT")


def is_live_now(user_id: Optional[str]) -> bool:
    """The user trades LIVE, read from the in-memory registry only (never loads it)."""
    if not user_id:
        return False
    from app.broker import registry as broker_registry

    with broker_registry._REGISTRY_LOCK:
        reg = broker_registry._user_broker_registries.get(user_id)
    return bool(reg is not None and reg.is_live_trading_enabled())


def is_real_position(setup: Any) -> bool:
    """An open algo position that was bought with a real broker order."""
    if not getattr(setup, "has_active_position", False):
        return False
    order_id = str(getattr(setup, "order_id", None) or "")
    return bool(order_id) and not order_id.startswith(_SIMULATED_ORDER_PREFIXES)


def buy_in_flight(setup: Any) -> bool:
    """A BUY was triggered or sent and its result is not known yet."""
    from app.strategy.three_candle_engine import ThreeCandleState

    state = getattr(setup, "state", None)
    # A triggered BUY of a paused algo is never sent (again).
    return state == ThreeCandleState.ORDER_PENDING or (
        state == ThreeCandleState.ENTRY_TRIGGERED and bool(getattr(setup, "data_feed_valid", False)))


def contract_locked(user_id: Optional[str], setup: Any) -> bool:
    """The leg's strike may not change: it holds a position, or a LIVE BUY for it is on its way."""
    if getattr(setup, "has_active_position", False):
        return True
    return buy_in_flight(setup) and is_live_now(user_id)


def real_exposure(user_id: Optional[str]) -> list[str]:
    """Option symbols the algo holds (or is buying / selling right now) with real orders."""
    if not user_id:
        return []
    from app.strategy import user_strategy_registry as usr

    with usr._REGISTRY_LOCK:
        engines = list(usr._user_side_engines.get(user_id, {}).values())
        legacy = usr._user_strategy_engines.get(user_id)
    if legacy is not None:
        engines.append(legacy)
    live = is_live_now(user_id)
    out: list[str] = []
    for eng in engines:
        s = eng.setup
        if is_real_position(s) or (live and buy_in_flight(s)):
            out.append(str(s.selected_contract_id or s.instrument_id))
    return list(dict.fromkeys(out))
