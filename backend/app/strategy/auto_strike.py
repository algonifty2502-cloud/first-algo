"""Auto-strike: keep a running leg's strike out of the money as NIFTY moves.

Rule (per leg, only when the user switched Auto-Strike ON for it):
  ATM = NIFTY spot rounded to the nearest 50 (same as the Overview strike list).
  CE: when the selected strike is below ATM (in the money), move it to ATM + 100.
  PE: when the selected strike is above ATM (in the money), move it to ATM - 100.
  A strike equal to ATM or out of the money is left alone.

Example (CE): ATM 25600, strike 25700. NIFTY rises, ATM becomes 25750 -> 25700 is ITM -> strike 25850.

It runs on the server for a running algo, so it works with the browser closed. A leg holding an
open position is never moved (its SL / target keep watching the bought contract); the check runs
again on the next ticks, so the move happens once that position closes. The move uses the same
re-binding as a manual strike edit; the strategy engine itself is unchanged.
"""
from __future__ import annotations

import logging
import threading
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

logger = logging.getLogger(__name__)

STRIKE_STEP = 50
OTM_GAP = 100

_IN_FLIGHT: set[str] = set()
_IN_FLIGHT_LOCK = threading.Lock()


def atm_strike(spot: Decimal | float | str) -> int:
    """Nearest 50, halves rounded up (matches Math.round on the Overview page)."""
    steps = (Decimal(str(spot)) / STRIKE_STEP).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(steps) * STRIKE_STEP


def target_strike(side: str, current: float | int, atm: int) -> Optional[int]:
    """New strike when the current one has gone ITM, else None."""
    cur = int(round(float(current)))
    if side == "CE" and cur < atm:
        return atm + OTM_GAP
    if side == "PE" and cur > atm:
        return atm - OTM_GAP
    return None


def on_index_tick(spot: Decimal, skip_live: bool = False) -> None:
    """Called for every NIFTY index tick (feed thread): schedule moves; never blocks on I/O."""
    from app.execution.live_state import contract_locked, is_live_now
    from app.strategy.algo_state import auto_strike_sides
    from app.strategy.user_strategy_registry import get_active_dual_engine_contexts

    try:
        atm = atm_strike(spot)
    except Exception:
        return
    for user_id, engines, bindings in get_active_dual_engine_contexts():
        if skip_live and is_live_now(user_id):
            continue
        # Only a running algo (Start pressed) moves strikes; a paused one keeps the user's choice.
        if not any(getattr(e.setup, "data_feed_valid", False) for e in engines.values()):
            continue
        auto = auto_strike_sides(user_id)
        if not (auto.get("CE") or auto.get("PE")):
            continue
        moves: dict[str, int] = {}
        for side in ("CE", "PE"):
            if not auto.get(side):
                continue
            eng = engines.get(side)
            cur = bindings.get(side, {}).get("strike")
            if eng is None or cur is None or contract_locked(user_id, eng.setup):
                continue
            new = target_strike(side, cur, atm)
            if new is not None:
                moves[side] = new
        if moves:
            _schedule(user_id, moves, atm)


def _schedule(user_id: str, moves: dict[str, int], atm: int) -> None:
    with _IN_FLIGHT_LOCK:
        if user_id in _IN_FLIGHT:
            return
        _IN_FLIGHT.add(user_id)

    def _run() -> None:
        try:
            apply_moves(user_id, moves, atm)
        except Exception:
            logger.exception("Auto-strike move failed for %s", user_id)
        finally:
            with _IN_FLIGHT_LOCK:
                _IN_FLIGHT.discard(user_id)

    threading.Thread(target=_run, name=f"auto-strike-{user_id[:8]}", daemon=True).start()


def apply_moves(user_id: str, moves: dict[str, int], atm: int, db=None) -> dict[str, int]:
    """Re-bind the leg(s) to the new strike(s), subscribe the new tokens and save the choice."""
    from app import db as app_db
    from app.audit.service import record_event
    from app.execution.live_state import contract_locked
    from app.strategy.algo_state import is_algo_running, set_algo_running
    from app.strategy.user_strategy_registry import (
        bind_user_dual_contracts,
        get_user_dual_bindings,
        get_user_dual_strategy_engines,
    )

    def _do(session) -> dict[str, int]:
        session.info["user_id"] = user_id
        bindings = get_user_dual_bindings(user_id)
        engines = get_user_dual_strategy_engines(user_id, session)
        applied: dict[str, int] = {}
        for side, new in moves.items():
            # Re-check: a position may have opened since the tick that scheduled this.
            eng = engines.get(side)
            cur = bindings.get(side, {}).get("strike")
            if eng is None or cur is None or contract_locked(user_id, eng.setup):
                continue
            if target_strike(side, cur, atm) == new:
                applied[side] = new
        if not applied:
            return {}

        ce = bindings.get("CE", {})
        pe = bindings.get("PE", {})
        ce_strike = float(applied.get("CE", ce.get("strike")))
        pe_strike = float(applied.get("PE", pe.get("strike")))
        expiry = ce.get("expiry_date") or pe.get("expiry_date")
        ce_lots = int(ce.get("lots") or 1)
        pe_lots = int(pe.get("lots") or 1)

        new_bindings = bind_user_dual_contracts(
            user_id=user_id,
            db=session,
            ce_strike=ce_strike,
            pe_strike=pe_strike,
            expiry=expiry,
            ce_lots=ce_lots,
            pe_lots=pe_lots,
        )
        try:
            from app.market_data.angel_one_feed import MODE_LTP, angel_one_feed

            for side in applied:
                tok = new_bindings.get(side, {}).get("token")
                if tok:
                    angel_one_feed.subscribe(str(tok), exchange_type=2, mode=MODE_LTP)
        except Exception as exc:
            logger.warning("Auto-strike: could not subscribe new token for %s: %s", user_id, exc)

        if is_algo_running(user_id, session):
            set_algo_running(user_id, True, session, ce_strike=ce_strike, pe_strike=pe_strike,
                             expiry=expiry, ce_lots=ce_lots, pe_lots=pe_lots)
        for side, new in applied.items():
            old = bindings.get(side, {}).get("strike")
            record_event(
                session,
                category="strategy",
                event="auto_strike_changed",
                message=f"Auto-strike: NIFTY {side} {int(float(old))} went ITM (ATM {atm}); moved to {new}.",
                instrument_identifier=new_bindings.get(side, {}).get("symbol"),
                details={"side": side, "old_strike": int(float(old)), "new_strike": new, "atm": atm},
            )
        session.commit()
        logger.info("Auto-strike for %s: ATM %s, moved %s", user_id, atm, applied)
        return applied

    if db is not None:
        return _do(db)
    with app_db.SessionLocal() as session:
        return _do(session)
