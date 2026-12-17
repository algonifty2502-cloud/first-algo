"""PAPER "Reset Daily P&L": today's Daily P&L restarts at 0.00 without touching trades or capital."""
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db import Base
from app.execution.schemas import PaperFillRequest, PaperOrderRequest
from app.execution.service import _daily_net_pnl, apply_paper_fill, place_paper_order
from app.options.schemas import SimulatedMasterRequest
from app.options.service import build_simulated_master, select_contract
from app.portfolio.models import PaperDailyPnlResetRecord
from app.portfolio.schemas import PortfolioAccountUpdate
from app.portfolio.service import portfolio_summary, reset_daily_pnl, update_portfolio_account


@pytest.fixture
def paper_db():
    eng = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(eng)
    with Session(eng) as session:
        snap_id, _c, _s, entries = build_simulated_master(session, SimulatedMasterRequest(
            reference_spot=Decimal("24500"), strike_step=Decimal("50"), lot_size=65, expiry=date(2099, 1, 29),
        ))
        atm = next(e for e in entries if e.is_atm)
        select_contract(session, snap_id, atm.instrument_identifier)
        update_portfolio_account(session, PortfolioAccountUpdate(total_capital=Decimal("100000.00")))
        yield session, atm.instrument_identifier
    eng.dispose()


def _round_trip(session, symbol, tag, buy, sell):
    o = place_paper_order(session, PaperOrderRequest(client_order_id=f"B-{tag}", instrument_identifier=symbol,
                                                     side="BUY", quantity=65, reference_price=Decimal(buy)))
    apply_paper_fill(session, o.order_id, PaperFillRequest(client_fill_id=f"FB-{tag}", quantity=65, price=Decimal(buy)))
    o = place_paper_order(session, PaperOrderRequest(client_order_id=f"S-{tag}", instrument_identifier=symbol,
                                                     side="SELL", quantity=65, reference_price=Decimal(sell)))
    apply_paper_fill(session, o.order_id, PaperFillRequest(client_fill_id=f"FS-{tag}", quantity=65, price=Decimal(sell)))


def test_reset_sets_daily_pnl_to_zero_and_keeps_history(paper_db):
    session, symbol = paper_db
    _round_trip(session, symbol, "1", "100.00", "80.00")  # a loss today
    before = portfolio_summary(session)
    assert before.daily_pnl < 0 and _daily_net_pnl(session) < 0

    after = reset_daily_pnl(session)
    assert after.daily_pnl == 0
    assert after.realized_pnl == before.realized_pnl          # trade history untouched
    assert after.total_capital == before.total_capital        # capital untouched
    # The daily max-loss gate keeps counting the whole day: a reset only re-bases the display.
    assert _daily_net_pnl(session) == before.daily_pnl

    _round_trip(session, symbol, "2", "100.00", "110.00")     # a later win counts from zero
    later = portfolio_summary(session)
    assert later.daily_pnl > 0                                # display: from the reset
    assert _daily_net_pnl(session) == before.daily_pnl + later.daily_pnl  # gate: the whole day


def test_reset_from_an_earlier_day_is_ignored(paper_db):
    session, symbol = paper_db
    _round_trip(session, symbol, "1", "100.00", "80.00")
    reset_daily_pnl(session)
    rec = session.query(PaperDailyPnlResetRecord).one()
    rec.session_date = rec.session_date - timedelta(days=1)
    session.commit()
    assert portfolio_summary(session).daily_pnl < 0
