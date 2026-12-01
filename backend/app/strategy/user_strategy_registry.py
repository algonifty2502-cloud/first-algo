from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import db as app_db
from app.strategy.models import StrategySetupRecord
from app.strategy.three_candle_engine import (
    ThreeCandleSetup,
    ThreeCandleState,
    ThreeCandleStrategyEngine,
    three_candle_engine,
)
from app.strategy.three_candle_service import recover_active_strategy_engine

logger = logging.getLogger(__name__)

# User-scoped in-memory Strategy Engine registry
_user_strategy_engines: dict[str, ThreeCandleStrategyEngine] = {}


def get_user_strategy_engine(
    user_id: Optional[str] = None,
    db: Optional[Session] = None,
) -> ThreeCandleStrategyEngine:
    """
    Retrieve or recover an isolated ThreeCandleStrategyEngine for the specific user.
    Guarantees:
      - Starting or stopping User X's algo never affects User Y's algo.
      - User X and User Y have isolated setup state, active positions, stop loss, and targets.
      - Preserves approved three-candle breakout strategy rules per user.
    """
    if not user_id:
        return three_candle_engine

    if user_id in _user_strategy_engines:
        return _user_strategy_engines[user_id]

    # Recover from database or create fresh instance
    if db is not None:
        db.info["user_id"] = user_id
        engine = recover_active_strategy_engine(db, instrument_id="NIFTY")
    else:
        with app_db.SessionLocal() as session:
            session.info["user_id"] = user_id
            engine = recover_active_strategy_engine(session, instrument_id="NIFTY")

    engine.setup.user_id = user_id
    _user_strategy_engines[user_id] = engine
    logger.info("Initialized isolated ThreeCandleStrategyEngine for user %s (state=%s)", user_id, engine.setup.state.value)
    return engine


def get_active_user_strategy_engines() -> dict[str, ThreeCandleStrategyEngine]:
    """
    Returns all in-memory user strategy engines currently marked active (data_feed_valid=True).
    Ensures market ticks are routed strictly to users who have activated their algo.
    """
    return {
        uid: engine
        for uid, engine in _user_strategy_engines.items()
        if getattr(engine.setup, "data_feed_valid", False)
    }


def clear_user_strategy_engine(user_id: str) -> None:
    """Clear in-memory strategy state for user on logout."""
    _user_strategy_engines.pop(user_id, None)
    logger.info("Cleared ThreeCandleStrategyEngine for user %s", user_id)
