from __future__ import annotations

import logging
import threading
import time as pytime
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app import db as app_db
from app.options.models import OptionContractRecord
from app.strategy.models import StrategySetupRecord
from app.strategy import algo_state as _algo_state  # noqa: F401  (registers algo_run_state table)
from app.strategy.three_candle_engine import (
    ThreeCandleSetup,
    ThreeCandleState,
    ThreeCandleStrategyEngine,
    three_candle_engine,
)
from app.strategy.three_candle_service import recover_active_strategy_engine

logger = logging.getLogger(__name__)

_REGISTRY_LOCK = threading.RLock()

# User-scoped in-memory Strategy Engine registry (legacy NIFTY engine + simultaneous CE & PE engines)
_user_strategy_engines: dict[str, ThreeCandleStrategyEngine] = {}
_user_side_engines: dict[str, dict[str, ThreeCandleStrategyEngine]] = {}
_user_contract_bindings: dict[str, dict[str, dict[str, Any]]] = {}
_STRIKE_WARMUP_AT: dict[tuple[str, str], float] = {}


def _warmup_strike_rate_and_candles(
    user_id: Optional[str],
    side: str,
    symbol: str,
    token: Optional[str],
    side_engine: ThreeCandleStrategyEngine,
) -> None:
    """
    Non-blocking warmup from connected Angel One broker for the selected CE/PE strike:
    1. Fetch live NFO option LTP so fill/display rate always reflects the selected strike.
    2. Seed today's recent completed 5m NFO candles into the engine if currently IDLE.
    """
    if not user_id or not token:
        return
    cache_key = (user_id, str(token))
    now_mono = pytime.monotonic()
    with _REGISTRY_LOCK:
        last_at = _STRIKE_WARMUP_AT.get(cache_key, 0.0)
        if now_mono - last_at < 8.0:
            return
        _STRIKE_WARMUP_AT[cache_key] = now_mono

    def _run() -> None:
        try:
            from app.broker.base import BrokerType
            from app.broker.registry import get_user_broker_registry
            from app.execution.live_state import is_live_now
            from app.market_data.angel_one_feed import angel_one_feed
            from app.market_data.candle_aggregator import MARKET_TZ, candle_aggregator
            from app.strategy.three_candle_engine import CandleData

            reg = get_user_broker_registry(user_id)
            adapter = reg.get_adapter(BrokerType.ANGEL_ONE)
            is_live = bool(
                getattr(adapter, "_connected", False)
                and (getattr(adapter, "_live_authenticated", False) or not getattr(adapter, "_sandbox", True))
            )
            if not is_live:
                return

            # 1. Fetch exact live LTP for this strike
            q = adapter.fetch_quote(mode="LTP", exchange="NFO", token=str(token))
            fetched = (q.get("data") or {}).get("fetched") or []
            if fetched and fetched[0].get("ltp"):
                live_px = Decimal(str(fetched[0]["ltp"]))
                if live_px > 0:
                    angel_one_feed.last_ltp[str(token)] = live_px
                    angel_one_feed.last_ltp[symbol] = live_px
                    candle_aggregator._last_ltp[symbol] = live_px
                    side_engine.setup.option_live_premium = live_px
                    side_engine.setup.last_tick_price = live_px

            # 2. Seed today's recent 5m candles for this strike if engine has no active position/setup.
            # A finished setup (old / invalidated / expired / closed, e.g. left over from an earlier
            # day or a strike change) does not block it: the candles are replayed from 09:15.
            if (
                not side_engine.setup.has_active_position
                and side_engine.setup.state in (
                    ThreeCandleState.IDLE,
                    ThreeCandleState.INVALIDATED,
                    ThreeCandleState.EXPIRED,
                    ThreeCandleState.POSITION_CLOSED,
                )
                and side_engine.setup.selected_contract_id == symbol
            ):
                now_ist = datetime.now(MARKET_TZ)
                from_ist = now_ist.replace(hour=9, minute=15, second=0, microsecond=0)
                if now_ist > from_ist:
                    bars = adapter.fetch_historical_candles(
                        exchange="NFO",
                        symbol_token=str(token),
                        interval="FIVE_MINUTE",
                        from_date=from_ist.strftime("%Y-%m-%d %H:%M"),
                        to_date=now_ist.strftime("%Y-%m-%d %H:%M"),
                        live=is_live_now(user_id),
                    )
                    # Only feed completed bars (exclude current still-forming 5m bucket)
                    cur_bucket_start = now_ist.replace(
                        minute=(now_ist.minute // 5) * 5, second=0, microsecond=0
                    ).astimezone(timezone.utc)
                    candles: list[CandleData] = []
                    forming_high: Optional[Decimal] = None
                    for bar in bars[-24:]:
                        try:
                            ts = datetime.fromisoformat(str(bar["timestamp"]).replace("Z", "+00:00"))
                            if ts.tzinfo is None:
                                ts = ts.replace(tzinfo=MARKET_TZ)
                            ts_utc = ts.astimezone(timezone.utc)
                            if ts_utc >= cur_bucket_start:
                                forming_high = Decimal(str(bar["high"]))
                                continue
                            candles.append(CandleData(
                                open=Decimal(str(bar["open"])),
                                high=Decimal(str(bar["high"])),
                                low=Decimal(str(bar["low"])),
                                close=Decimal(str(bar["close"])),
                                timestamp=ts_utc,
                                volume=int(bar.get("volume") or 0),
                            ))
                        except Exception:
                            continue
                    replay_history_candles(side_engine, symbol, candles, forming_high)
        except Exception as exc:
            logger.debug("Strike warmup failed for %s (%s): %s", symbol, token, exc)

    threading.Thread(target=_run, name=f"strike-warmup-{side}-{token}", daemon=True).start()


def forget_strike_warmup(user_id: str, token: str) -> None:
    """The leg comes back to a strike it left a moment ago: its candles must be read again."""
    with _REGISTRY_LOCK:
        _STRIKE_WARMUP_AT.pop((user_id, token), None)


def _warn_contract_fallback(session: Session, user_id: Optional[str], side: str, strike: float,
                            expiry: Optional[str], inst: Optional[dict[str, Any]]) -> None:
    """The bound contract differs from the requested strike / expiry (e.g. the saved expiry has passed):
    say so in System & logs instead of switching silently."""
    if not inst:
        return
    got_strike = float(inst.get("strike") or 0)
    got_expiry = str(inst.get("expiry_date") or "")
    if abs(got_strike - strike) < 0.01 and (not expiry or got_expiry == str(expiry)):
        return
    msg = (f"NIFTY {side} {int(strike)} ({expiry}) not available; algo uses {inst.get('symbol')} "
           f"(strike {int(got_strike)}, expiry {got_expiry}).")
    logger.warning("Contract fallback for %s: %s", user_id, msg)
    if not user_id:
        return
    try:
        from app.audit.service import record_event

        record_event(session, category="strategy", event="contract_fallback", severity="WARNING", message=msg,
                     instrument_identifier=str(inst.get("symbol") or ""),
                     details={"side": side, "requested_strike": strike, "requested_expiry": expiry,
                              "bound_strike": got_strike, "bound_expiry": got_expiry})
    except Exception as exc:
        logger.debug("Could not record contract fallback: %s", exc)


_FINISHED_STATES = (
    ThreeCandleState.IDLE,
    ThreeCandleState.INVALIDATED,
    ThreeCandleState.EXPIRED,
    ThreeCandleState.POSITION_CLOSED,
)


def replay_history_candles(side_engine: ThreeCandleStrategyEngine, symbol: str, candles: list,
                           forming_high: Optional[Decimal] = None) -> bool:
    """Replay today's completed candles so a setup already forming before Start is not missed.

    The replay runs on a scratch copy of the engine and the result is swapped in at the end, so a
    live tick can never see a half-replayed state. A breakout found in past candles already
    happened before the algo started: it is expired, never turned into a BUY at today's price.
    forming_high is the high so far of the candle still forming: a breakout already seen in it is
    also in the past. Returns True when the replayed state was applied.
    """
    from dataclasses import replace as dc_replace

    if not candles:
        return False
    scratch = ThreeCandleStrategyEngine(side_engine.instrument_id)
    scratch.setup = dc_replace(side_engine.setup)
    for candle in candles:
        scratch.process_candle(candle)
        if scratch.setup.state == ThreeCandleState.ENTRY_TRIGGERED and not scratch.setup.has_active_position:
            scratch._expire("Breakout happened before the algo started (history); not traded.")
    waiting = scratch.setup
    if forming_high is not None and waiting.state == ThreeCandleState.WAITING_FOR_THIRD_CANDLE_BREAKOUT \
            and waiting.entry_trigger_level is not None and forming_high > waiting.entry_trigger_level:
        scratch._expire("Breakout happened before the algo started (this candle); not traded.")
    live = side_engine.setup
    # Apply only if the live engine did not move on meanwhile (no position, same contract, still finished).
    if live.has_active_position or live.state not in _FINISHED_STATES or live.selected_contract_id != symbol:
        return False
    result = scratch.setup
    result.option_live_premium = live.option_live_premium
    result.last_tick_price = live.last_tick_price
    result.last_tick_time = live.last_tick_time
    result.data_feed_valid = live.data_feed_valid
    side_engine.history.extend(scratch.history)
    side_engine.setup = result
    return True


_ENSURED_CONTRACTS: set[tuple[int, str]] = set()


def _ensure_option_contract_record(db: Session, inst: dict[str, Any], side: str) -> None:
    """Idempotently register a resolved Angel One CE/PE option contract in option_contracts."""
    symbol = inst.get("symbol")
    expiry_str = inst.get("expiry_date")
    strike_val = inst.get("strike")
    if not symbol or not expiry_str or strike_val is None:
        return
    # Contract rows are global and never removed: once written by this process, every later
    # feed poll skips the database write.
    ensured_key = (id(db.bind), str(symbol)) if db.bind is not None else None
    if ensured_key is not None and ensured_key in _ENSURED_CONTRACTS:
        return
    try:
        expiry_date = datetime.strptime(str(expiry_str), "%Y-%m-%d").date()
        row = {
            "instrument_identifier": str(symbol),
            "underlying": "NIFTY",
            "segment": "OPTIONS",
            "option_type": side,
            "strike_price": strike_val,
            "expiry": expiry_date,
            "source": "angel_one",
        }
        dialect = db.bind.dialect.name if db.bind else ""
        if dialect == "postgresql":
            db.execute(
                pg_insert(OptionContractRecord)
                .values([row])
                .on_conflict_do_nothing(index_elements=["instrument_identifier"])
            )
            db.commit()
            if ensured_key is not None:
                _ENSURED_CONTRACTS.add(ensured_key)
        elif dialect == "sqlite":
            db.execute(
                sqlite_insert(OptionContractRecord)
                .values([row])
                .on_conflict_do_nothing(index_elements=["instrument_identifier"])
            )
            db.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        logger.debug("Could not upsert option contract %s: %s", symbol, exc)


def get_user_strategy_engine(
    user_id: Optional[str] = None,
    db: Optional[Session] = None,
) -> ThreeCandleStrategyEngine:
    """
    Retrieve or recover an isolated ThreeCandleStrategyEngine for the specific user.
    """
    if not user_id:
        return three_candle_engine

    with _REGISTRY_LOCK:
        if user_id in _user_strategy_engines:
            return _user_strategy_engines[user_id]

    if db is not None:
        db.info["user_id"] = user_id
        engine = recover_active_strategy_engine(db, instrument_id="NIFTY")
    else:
        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            engine = recover_active_strategy_engine(session, instrument_id="NIFTY")

    engine.setup.user_id = user_id
    # Running/paused comes only from the persisted switch (Start Algo / Pause / Emergency /
    # square-off). Sign-in, sign-out or reload never start a paused algo.
    from app.strategy.algo_state import is_algo_running

    engine.setup.data_feed_valid = is_algo_running(user_id, db)
    with _REGISTRY_LOCK:
        if user_id not in _user_strategy_engines:
            _user_strategy_engines[user_id] = engine
            logger.info("Initialized isolated ThreeCandleStrategyEngine for user %s (state=%s)", user_id, engine.setup.state.value)
        return _user_strategy_engines[user_id]


def get_user_dual_strategy_engines(
    user_id: Optional[str] = None,
    db: Optional[Session] = None,
) -> dict[str, ThreeCandleStrategyEngine]:
    """
    Retrieve or initialize isolated simultaneous 3-candle engines for BOTH NIFTY CE and NIFTY PE.
    Each side evaluates its own option contract's 5m candles & live ticks independently.
    """
    key = user_id or "__default__"
    with _REGISTRY_LOCK:
        if key in _user_side_engines:
            return _user_side_engines[key]

    def _load_or_init(session: Session) -> dict[str, ThreeCandleStrategyEngine]:
        if user_id:
            session.info["user_id"] = user_id
        from app.execution.models import PaperPositionRecord

        open_positions = list(
            session.scalars(select(PaperPositionRecord).where(PaperPositionRecord.status == "OPEN"))
        )
        open_by_side = {
            ("PE" if pos.instrument_identifier.upper().endswith("PE") else "CE"): pos
            for pos in open_positions
        }

        from app.strategy.algo_state import is_algo_running

        algo_running = is_algo_running(user_id, session)
        engines: dict[str, ThreeCandleStrategyEngine] = {}
        # LIVE positions have no paper record: recover the strike setup that still holds
        # (or is exiting) a position so SL / target keep protecting the demat after a restart.
        live_open_by_side: dict[str, str] = {}
        for rec in session.scalars(
            select(StrategySetupRecord)
            .where(
                StrategySetupRecord.state.in_([
                    ThreeCandleState.POSITION_OPEN.value,
                    ThreeCandleState.STOP_LOSS_TRIGGERED.value,
                    ThreeCandleState.TARGET_TRIGGERED.value,
                    ThreeCandleState.EXIT_ORDER_PENDING.value,
                    ThreeCandleState.ORDER_PENDING.value,
                ]),
                StrategySetupRecord.selected_contract_id.is_not(None),
            )
            .order_by(StrategySetupRecord.created_at.desc())
        ):
            rec_side = "PE" if str(rec.selected_contract_id).upper().endswith("PE") else "CE"
            if rec.instrument_id and not str(rec.instrument_id).startswith("NIFTY_") and rec.instrument_id != "NIFTY":
                live_open_by_side.setdefault(rec_side, rec.instrument_id)

        for side in ("CE", "PE"):
            open_pos = open_by_side.get(side)
            inst_id = open_pos.instrument_identifier if open_pos else live_open_by_side.get(side, f"NIFTY_{side}")
            eng = recover_active_strategy_engine(session, instrument_id=inst_id)
            eng.setup.user_id = user_id
            if eng.setup.state in (ThreeCandleState.ORDER_PENDING, ThreeCandleState.EXIT_ORDER_PENDING):
                # Restarted while a broker confirmation was in flight: keep monitoring it as open.
                # The live exit re-reads the demat quantity, so an unfilled order is closed as FLAT.
                eng.setup.state = ThreeCandleState.POSITION_OPEN
                eng.setup.has_active_position = True
            if open_pos is not None:
                eng.setup.selected_contract_id = open_pos.instrument_identifier
                eng.setup.has_active_position = True
                if eng.setup.state in (
                    ThreeCandleState.IDLE,
                    ThreeCandleState.POSITION_CLOSED,
                    ThreeCandleState.INVALIDATED,
                    ThreeCandleState.EXPIRED,
                ):
                    eng.setup.state = ThreeCandleState.POSITION_OPEN
                    eng.setup.option_entry_avg_price = open_pos.average_entry_price
                    if eng.setup.stop_loss_level is None:
                        eng.setup.stop_loss_level = open_pos.stop_loss_price
                    if eng.setup.target_level is None:
                        eng.setup.target_level = open_pos.target_price
            # Follow the persisted Start/Pause switch (open positions are still monitored
            # for SL / target / square-off via has_active_position).
            eng.setup.data_feed_valid = algo_running
            engines[side] = eng
        return engines

    if db is not None:
        engines = _load_or_init(db)
    else:
        with app_db.SessionLocal() as session:
            engines = _load_or_init(session)

    with _REGISTRY_LOCK:
        if key not in _user_side_engines:
            _user_side_engines[key] = engines
            _user_contract_bindings.setdefault(key, {})
        return _user_side_engines[key]


def bind_user_dual_contracts(
    user_id: Optional[str],
    db: Optional[Session] = None,
    ce_strike: Optional[float] = None,
    pe_strike: Optional[float] = None,
    expiry: Optional[str] = None,
    ce_lots: Optional[int] = None,
    pe_lots: Optional[int] = None,
    activate: Optional[bool] = None,
    keep_busy_legs: bool = False,
) -> dict[str, dict[str, Any]]:
    """
    Resolve active NIFTY CE and NIFTY PE contracts for a user, register tokens with the
    candle aggregator, and update each side's independent ThreeCandleStrategyEngine.
    Preserves any open position's bound contract cleanly so an active trade SL/Target never drops.
    keep_busy_legs (auto-strike): a leg whose setup waits for its breakout also stays as it is.
    """
    from app.execution.live_state import contract_locked
    from app.strategy.auto_strike import leg_busy
    from app.market_data.angel_one_feed import angel_one_feed, NIFTY_NSE_TOKEN
    from app.market_data.candle_aggregator import candle_aggregator
    from app.options.live_market_service import live_option_service
    from app.options.service import get_selected_contract

    key = user_id or "__default__"
    engines = get_user_dual_strategy_engines(user_id, db=db)

    def _run_bind(session: Session) -> dict[str, dict[str, Any]]:
        if user_id:
            session.info["user_id"] = user_id

        selected = get_selected_contract(session)
        selected_contract = selected[2] if selected else None

        # A running algo called without strikes (feed start, restart) stays on the strikes it trades:
        # the ones in memory, else the last ones saved with it (also after an auto-strike move). The
        # day's old page selection never pulls it back.
        keep_ce, keep_pe, keep_expiry, keep_lots = None, None, None, {}
        if user_id and ce_strike is None and pe_strike is None:
            from app.strategy.algo_state import is_algo_running, read_algo_start_params

            if is_algo_running(user_id, session):
                saved = read_algo_start_params(user_id, session)
                with _REGISTRY_LOCK:
                    bound = dict(_user_contract_bindings.get(key, {}))
                b_ce, b_pe = bound.get("CE", {}), bound.get("PE", {})
                keep_ce = b_ce.get("strike") or saved.get("ce_strike")
                keep_pe = b_pe.get("strike") or saved.get("pe_strike")
                keep_expiry = b_ce.get("expiry_date") or b_pe.get("expiry_date") or saved.get("expiry")
                keep_lots = {} if bound else {"CE": saved.get("ce_lots"), "PE": saved.get("pe_lots")}

        active_expiry = expiry or keep_expiry
        if not active_expiry and selected_contract and getattr(selected_contract, "expiry", None):
            active_expiry = selected_contract.expiry.strftime("%Y-%m-%d")
        if not active_expiry:
            live_exps = live_option_service.get_live_expiries(count=1)
            if live_exps:
                active_expiry = live_exps[0].date

        nifty_ltp = angel_one_feed.last_ltp.get(NIFTY_NSE_TOKEN)
        spot_atm = float(round(float(nifty_ltp) / 50.0) * 50) if nifty_ltp else 25600.0

        with _REGISTRY_LOCK:
            existing_bindings = dict(_user_contract_bindings.get(key, {}))

        eff_ce_strike = ce_strike if ce_strike is not None else keep_ce
        if eff_ce_strike is None:
            if selected_contract and selected_contract.option_type == "CE":
                eff_ce_strike = float(selected_contract.strike_price)
            elif existing_bindings.get("CE", {}).get("strike") is not None:
                eff_ce_strike = float(existing_bindings["CE"]["strike"])
            else:
                eff_ce_strike = spot_atm

        eff_pe_strike = pe_strike if pe_strike is not None else keep_pe
        if eff_pe_strike is None:
            if selected_contract and selected_contract.option_type == "PE":
                eff_pe_strike = float(selected_contract.strike_price)
            elif existing_bindings.get("PE", {}).get("strike") is not None:
                eff_pe_strike = float(existing_bindings["PE"]["strike"])
            else:
                eff_pe_strike = spot_atm

        next_bindings: dict[str, dict[str, Any]] = {}
        for side, target_strike, explicit_lots in (
            ("CE", eff_ce_strike, ce_lots),
            ("PE", eff_pe_strike, pe_lots),
        ):
            eng = engines[side]
            # Holding a position, or a LIVE BUY on its way: this leg stays on its contract.
            locked = contract_locked(user_id, eng.setup) or (keep_busy_legs and leg_busy(user_id, side, eng.setup))
            prev = existing_bindings.get(side, {})
            lots = max(1, int(explicit_lots)) if explicit_lots is not None else max(1, int(prev.get("lots") or keep_lots.get(side) or 1))

            inst: Optional[dict[str, Any]] = None
            # Keep active open position contract locked until closed
            if locked and eng.setup.selected_contract_id:
                inst = live_option_service.get_instrument_by_symbol(eng.setup.selected_contract_id)
                if not inst:
                    inst = {
                        "symbol": eng.setup.selected_contract_id,
                        "token": prev.get("token"),
                        "strike": prev.get("strike", target_strike),
                        "expiry_date": active_expiry,
                    }
            elif active_expiry:
                inst = live_option_service.find_nearest_contract(float(target_strike), active_expiry, side)
                _warn_contract_fallback(session, user_id, side, float(target_strike), active_expiry, inst)

            if inst and inst.get("symbol"):
                sym = str(inst["symbol"])
                tok = str(inst["token"]) if inst.get("token") else None
                _ensure_option_contract_record(session, inst, side)
                if tok:
                    candle_aggregator.register_instrument_token(tok, sym)
                if not locked:
                    if eng.instrument_id != sym:
                        eng.instrument_id = sym
                        eng.setup.instrument_id = sym
                    if eng.setup.selected_contract_id != sym:
                        eng.set_selected_contract(sym)
                next_bindings[side] = {
                    "symbol": sym,
                    "token": tok,
                    "strike": inst.get("strike", target_strike),
                    "expiry_date": inst.get("expiry_date", active_expiry),
                    "lot_size": int(float(inst.get("lotsize") or 65)),  # exchange lot size
                    "lots": lots,
                }
                if not locked and active_expiry and str(inst.get("expiry_date")) != str(active_expiry):
                    # Another expiry was found instead of the chosen one: LIVE never buys it.
                    next_bindings[side]["requested_expiry"] = str(active_expiry)
            else:
                next_bindings[side] = {
                    "symbol": eng.setup.selected_contract_id or f"NIFTY_{side}",
                    "token": prev.get("token"),
                    "strike": target_strike,
                    "expiry_date": active_expiry,
                    "lot_size": 65,
                    "lots": lots,
                }

            if activate is True:
                eng.setup.data_feed_valid = True
            elif activate is False:
                eng.setup.data_feed_valid = False

            if inst and inst.get("token") and user_id:
                _warmup_strike_rate_and_candles(
                    user_id=user_id,
                    side=side,
                    symbol=next_bindings[side]["symbol"],
                    token=str(inst["token"]),
                    side_engine=eng,
                )

        with _REGISTRY_LOCK:
            _user_contract_bindings[key] = next_bindings
        return next_bindings

    if db is not None:
        return _run_bind(db)
    with app_db.SessionLocal() as session:
        return _run_bind(session)


def get_user_dual_bindings(user_id: Optional[str] = None) -> dict[str, dict[str, Any]]:
    key = user_id or "__default__"
    with _REGISTRY_LOCK:
        return {side: dict(meta) for side, meta in _user_contract_bindings.get(key, {}).items()}


def get_active_user_strategy_engines() -> dict[str, ThreeCandleStrategyEngine]:
    """
    Returns all in-memory user strategy engines currently marked active (data_feed_valid=True).
    """
    with _REGISTRY_LOCK:
        return {
            uid: engine
            for uid, engine in _user_strategy_engines.items()
            if getattr(engine.setup, "data_feed_valid", False)
        }


def get_active_dual_engine_contexts() -> list[tuple[str, dict[str, ThreeCandleStrategyEngine], dict[str, dict[str, Any]]]]:
    """
    Returns active user contexts for dual CE & PE strategy monitoring.
    Includes users where either side has data_feed_valid=True or an active open position.
    """
    with _REGISTRY_LOCK:
        contexts: list[tuple[str, dict[str, ThreeCandleStrategyEngine], dict[str, dict[str, Any]]]] = []
        for uid, side_map in _user_side_engines.items():
            if uid == "__default__":
                continue
            ce_eng = side_map.get("CE")
            pe_eng = side_map.get("PE")
            is_active = any(
                eng is not None and (getattr(eng.setup, "data_feed_valid", False) or getattr(eng.setup, "has_active_position", False))
                for eng in (ce_eng, pe_eng)
            )
            if not is_active:
                continue
            bindings = {s: dict(meta) for s, meta in _user_contract_bindings.get(uid, {}).items()}
            contexts.append((uid, dict(side_map), bindings))
        return contexts


def clear_user_strategy_engine(user_id: str, force: bool = False) -> None:
    """
    Clear in-memory strategy state for a user on sign-out.
    A RUNNING algo is kept alive (it must keep trading after sign-out) unless `force` is set, and so
    is a paused one that still holds a real position: its SL / target must keep working.
    """
    if not force:
        from app.execution.live_state import real_exposure

        if real_exposure(user_id):
            logger.warning("Sign-out for user %s: a real position is open, keeping its SL / target active", user_id)
            return
        from app.strategy.algo_state import is_algo_running

        if is_algo_running(user_id):
            logger.info("Sign-out for user %s: algo is running, keeping strategy engines active", user_id)
            return
    with _REGISTRY_LOCK:
        _user_strategy_engines.pop(user_id, None)
        _user_side_engines.pop(user_id, None)
        _user_contract_bindings.pop(user_id, None)
    logger.info("Cleared ThreeCandleStrategyEngine for user %s", user_id)
