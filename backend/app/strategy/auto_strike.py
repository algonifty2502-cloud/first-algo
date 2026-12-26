"""Auto-strike: a running leg always trades the strike that belongs to the ATM of this moment.

Rule (per leg, only when the user switched Auto-Strike ON for it):
  ATM = NIFTY spot rounded to the nearest 50 (same as the Overview strike list).
  ATM is a full hundred (25500): that strike.
  ATM ends in 50 (25450): the next full hundred out of the money, CE 25500, PE 25400.
It does not matter whether the old strike was in or out of the money.

A leg keeps its strike while a trade can come out of it: C1 and C2 are complete and the breakout is
awaited, a candle has just closed and its official figures are on their way, a BUY is on its way, or a
position is open. It is looked at again on every NIFTY tick, so it moves as soon as that is over.

It runs on the server for a running algo, so it works with the browser closed. The move uses the same
re-binding as a manual strike edit (today's candles of the new strike are replayed, so a setup already
forming on it is known); the strategy engine itself is unchanged.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

logger = logging.getLogger(__name__)

STRIKE_STEP = 50
FULL_STEP = 100
# NIFTY often swings a few points around the spot where the strike changes. The first move is made at
# once; going straight back to the strike just left needs the spot this many points past that place.
RETURN_POINTS = 5
RETRY_SECONDS = 5.0  # after a move that did not work

_IN_FLIGHT: set[str] = set()
_IN_FLIGHT_LOCK = threading.Lock()
_LAST_MOVE: dict[tuple[str, str], tuple[int, int]] = {}  # (user, side) -> (old strike, new strike)
_RETRY_AT: dict[tuple[str, str], float] = {}


def atm_strike(spot: Decimal | float | str) -> int:
    """Nearest 50, halves rounded up (matches Math.round on the Overview page)."""
    steps = (Decimal(str(spot)) / STRIKE_STEP).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(steps) * STRIKE_STEP


def leg_strike(side: str, atm: int) -> int:
    """The full-hundred strike of this ATM: the ATM itself, else the next one out of the money."""
    down = atm // FULL_STEP * FULL_STEP
    return down if side == "PE" or down == atm else down + FULL_STEP


def target_strike(side: str, current: float | int, atm: int) -> Optional[int]:
    """The strike to move to, or None when the leg already has the right one."""
    new = leg_strike(side, atm)
    return None if int(round(float(current))) == new else new


def _swinging_back(user_id: str, side: str, current: int, new: int, spot: Decimal) -> bool:
    """`new` is the strike just left and the spot is still next to the place where it changed."""
    if _LAST_MOVE.get((user_id, side)) != (new, current):
        return False
    further = spot + RETURN_POINTS if current > new else spot - RETURN_POINTS
    return leg_strike(side, atm_strike(further)) == current


def leg_busy(user_id: Optional[str], side: str, setup) -> bool:
    """A trade can come out of this leg right now, or it is in one: auto-strike leaves it alone."""
    from app.execution.live_state import contract_locked
    from app.market_data.official_candles import leg_gate
    from app.strategy.three_candle_engine import ThreeCandleState as S

    if contract_locked(user_id, setup) or leg_gate(user_id or "", side).pending:
        return True
    if setup.state == S.WAITING_FOR_THIRD_CANDLE_BREAKOUT:
        # The breakout must come within Candle 3; a leg without ticks would never be told it is over.
        start = setup.c3_timestamp
        return start is None or datetime.now(timezone.utc) < start + timedelta(minutes=5)
    return setup.state in (S.SECOND_GREEN_CANDLE_CLOSE_CONFIRMED, S.ENTRY_TRIGGERED, S.ORDER_PENDING)


def on_index_tick(spot: Decimal, skip_live: bool = False) -> None:
    """Called for every NIFTY index tick (feed thread): schedule moves; never blocks on I/O."""
    from app.execution.live_state import is_live_now
    from app.strategy.algo_state import auto_strike_sides
    from app.strategy.user_strategy_registry import get_active_dual_engine_contexts

    try:
        spot = Decimal(str(spot))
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
            if eng is None or cur is None:
                continue
            new = target_strike(side, cur, atm)
            if (new is None or _swinging_back(user_id, side, int(round(float(cur))), new, spot)
                    or time.monotonic() < _RETRY_AT.get((user_id, side), 0.0)
                    or leg_busy(user_id, side, eng.setup)):
                continue
            moves[side] = new
        if moves:
            _schedule(user_id, moves, atm)


def _schedule(user_id: str, moves: dict[str, int], atm: int) -> None:
    with _IN_FLIGHT_LOCK:
        if user_id in _IN_FLIGHT:
            return
        _IN_FLIGHT.add(user_id)

    def _run() -> None:
        applied: dict[str, int] = {}
        try:
            applied = apply_moves(user_id, moves, atm)
        except Exception:
            logger.exception("Auto-strike move failed for %s", user_id)
        finally:
            for side in moves:
                if side not in applied:
                    _RETRY_AT[(user_id, side)] = time.monotonic() + RETRY_SECONDS
            with _IN_FLIGHT_LOCK:
                _IN_FLIGHT.discard(user_id)

    threading.Thread(target=_run, name=f"auto-strike-{user_id[:8]}", daemon=True).start()


def apply_moves(user_id: str, moves: dict[str, int], atm: int, db=None) -> dict[str, int]:
    """Re-bind the leg(s) to the new strike(s), subscribe the new tokens and save the choice."""
    from app import db as app_db
    from app.audit.service import record_event
    from app.market_data.angel_one_feed import MODE_LTP, angel_one_feed
    from app.options.live_market_service import live_option_service
    from app.strategy.algo_state import is_algo_running, set_algo_running
    from app.strategy.user_strategy_registry import (
        bind_user_dual_contracts,
        forget_strike_warmup,
        get_user_dual_bindings,
        get_user_dual_strategy_engines,
    )

    def _do(session) -> dict[str, int]:
        session.info["user_id"] = user_id
        bindings = get_user_dual_bindings(user_id)
        engines = get_user_dual_strategy_engines(user_id, session)
        applied: dict[str, int] = {}
        for side, new in moves.items():
            # Re-check: a setup may have become valid since the tick that scheduled this.
            eng = engines.get(side)
            cur = bindings.get(side, {}).get("strike")
            if eng is None or cur is None or leg_busy(user_id, side, eng.setup):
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

        # The new strike's prices are asked for first, so they arrive while the leg is being moved.
        for side, new in applied.items():
            try:
                inst = live_option_service.find_nearest_contract(float(new), expiry, side) if expiry else None
                if inst and inst.get("token"):
                    angel_one_feed.subscribe(str(inst["token"]), exchange_type=2, mode=MODE_LTP)
                    forget_strike_warmup(user_id, str(inst["token"]))
            except Exception as exc:
                logger.warning("Auto-strike: could not subscribe %s %s for %s: %s", side, new, user_id, exc)

        new_bindings = bind_user_dual_contracts(
            user_id=user_id,
            db=session,
            ce_strike=ce_strike,
            pe_strike=pe_strike,
            expiry=expiry,
            ce_lots=ce_lots,
            pe_lots=pe_lots,
            keep_busy_legs=True,
        )
        # A leg that became busy at the last moment, or whose strike does not exist, has not moved.
        bound = {side: float(new_bindings.get(side, {}).get("strike") or 0) for side in ("CE", "PE")}
        applied = {side: new for side, new in applied.items() if int(round(bound[side])) == new}
        if not applied:
            return {}
        ce_strike, pe_strike = bound["CE"] or ce_strike, bound["PE"] or pe_strike

        if is_algo_running(user_id, session):
            set_algo_running(user_id, True, session, ce_strike=ce_strike, pe_strike=pe_strike,
                             expiry=expiry, ce_lots=ce_lots, pe_lots=pe_lots)
        for side, new in applied.items():
            old = bindings.get(side, {}).get("strike")
            _LAST_MOVE[(user_id, side)] = (int(float(old)), new)
            record_event(
                session,
                category="strategy",
                event="auto_strike_changed",
                message=f"Auto-strike: NIFTY {side} {int(float(old))} moved to {new} (ATM {atm}).",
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
