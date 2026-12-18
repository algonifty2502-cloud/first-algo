"""PAPER fills at exactly the strategy's levels: entry = C2 high, SL exit = C2 low - 0.50, target exit = target."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from app.strategy.three_candle_engine import ThreeCandleState
from tests.test_algo_sides import CE_SYM, CE_TOK, PE_SYM, PE_TOK, T_C3, _run_setup, _tick, dual_user  # noqa: F401


def _orders(factory, user_id, symbol):
    from app.execution.models import PaperOrderRecord

    with factory() as s:
        s.info["user_id"] = user_id
        rows = s.scalars(select(PaperOrderRecord).where(PaperOrderRecord.instrument_identifier == symbol)
                         ).all()
        # BUY before SELL (one round trip per test).
        return sorted(((o.side, Decimal(o.average_fill_price), o.exit_reason) for o in rows), key=lambda r: r[0] != "BUY")


def _trade(factory, user_id, symbol):
    from app.execution.models import PaperTradeRecord

    with factory() as s:
        s.info["user_id"] = user_id
        return s.scalar(select(PaperTradeRecord).where(PaperTradeRecord.instrument_identifier == symbol))


def test_entry_fills_at_c2_high_not_at_the_breakout_tick_or_ask(dual_user):
    user_id, factory = dual_user
    _run_setup("CE")  # C2 high 150.00; breakout tick 150.50 (ask 150.50)
    assert _orders(factory, user_id, CE_SYM) == [("BUY", Decimal("150.0000"), None)]


def test_stop_loss_exits_at_exactly_the_sl_level(dual_user):
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, factory = dual_user
    _run_setup("PE")  # C2 high 119.00, C2 low 113.00 -> SL 112.50
    _tick(PE_TOK, "111.90", T_C3 + timedelta(seconds=5))  # breaks the SL (within 1%); bid 111.80
    assert get_user_dual_strategy_engines(user_id)["PE"].setup.state == ThreeCandleState.POSITION_CLOSED
    assert _orders(factory, user_id, PE_SYM) == [
        ("BUY", Decimal("119.0000"), None),
        ("SELL", Decimal("112.5000"), "STOP_LOSS"),
    ]
    trade = _trade(factory, user_id, PE_SYM)
    assert Decimal(trade.average_entry_price) == Decimal("119") and Decimal(trade.average_exit_price) == Decimal("112.5")
    assert Decimal(trade.gross_realized_pnl) == Decimal("-6.5") * 65


def test_target_exits_at_exactly_the_target_level(dual_user):
    from app.strategy.user_strategy_registry import get_user_dual_strategy_engines

    user_id, factory = dual_user
    _run_setup("CE")  # C2 150.00 / 143.00 -> target 150.00 + 0.8 * 7.00 = 155.60
    eng = get_user_dual_strategy_engines(user_id)["CE"]
    assert eng.setup.target_level == Decimal("155.60")
    _tick(CE_TOK, "156.40", T_C3 + timedelta(seconds=8))  # jumps past the target; bid 156.30
    assert eng.setup.state == ThreeCandleState.POSITION_CLOSED
    assert _orders(factory, user_id, CE_SYM) == [
        ("BUY", Decimal("150.0000"), None),
        ("SELL", Decimal("155.6000"), "TARGET"),
    ]


def test_level_helper_only_covers_strategy_entry_sl_and_target():
    from types import SimpleNamespace

    from app.execution.paper_bridge import _strategy_level_price

    s = SimpleNamespace(entry_trigger_level=Decimal("76.35"), stop_loss_level=Decimal("71.80"), target_level=Decimal("80.23"))
    assert _strategy_level_price(s) == Decimal("76.35")
    assert _strategy_level_price(s, "STOP_LOSS") == Decimal("71.80")
    assert _strategy_level_price(s, "TARGET") == Decimal("80.23")
    # Square-off, daily max loss and manual exits keep the live rate.
    for reason in ("SQUARE_OFF", "DAILY_MAX_LOSS", "MANUAL_EXIT", "EMERGENCY_STOP"):
        assert _strategy_level_price(s, reason) is None
    assert _strategy_level_price(SimpleNamespace(entry_trigger_level=None)) is None
