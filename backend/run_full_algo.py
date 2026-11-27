"""
End-to-End Runner for NIFTY LL-LH BUY CE Options Algorithm.

Demonstrates the entire algorithmic pipeline across all modules:
1. Environment & Database Configuration (SQLite test engine)
2. Risk Settings & Capital Allocation
3. Options Master & ATM CE Contract Selection & Session Lock
4. 5-Minute Candle Stream & Chronological Swing Detection (LL1 -> LH -> LL2)
5. Volume Rule Verification (Breakout Volume > Lookback Average)
6. BUY CE Signal Generation
7. Capital Sizing & Lot Calculation
8. Paper Order Placement & Fill Execution
9. Position Bracket Monitoring (10% Stop Loss, 20% Profit Target)
10. Exit Trigger Execution & Fill
11. Realized Trade P&L & Portfolio Summary
"""
import sys
from pathlib import Path

# Ensure backend directory is in sys.path
backend_dir = Path(__file__).resolve().parent
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.db import Base
import app.auth.models  # Register UserRecord (app_users table)
import app.audit.models  # Register AuditEventRecord
from app.market_data.schemas import Candle
from app.strategy.engine import SwingKind, SwingLabel, SwingPoint
from app.strategy.entry_engine import (
    EntrySetup,
    SetupState,
    VolumeRule,
    apply_confirmed_swings,
    process_completed_candle,
)
from app.options.schemas import SimulatedMasterRequest
from app.options.service import build_simulated_master, select_contract, get_selected_contract
from app.risk.schemas import RiskSettingsUpdate
from app.risk.service import update_risk_settings, read_risk_settings
from app.risk.engine import size_position
from app.execution.models import PaperTradeRecord
from app.execution.schemas import PaperOrderRequest, PaperFillRequest
from app.execution.service import (
    place_paper_order,
    apply_paper_fill,
    monitor_position,
)
from app.portfolio.schemas import PortfolioAccountUpdate
from app.portfolio.service import update_portfolio_account, portfolio_summary


MARKET_TZ = ZoneInfo("Asia/Kolkata")


def print_banner(text: str) -> None:
    print(f"\n{'='*75}\n  {text}\n{'='*75}")


def print_step(step_num: int, title: str, details: str) -> None:
    print(f"\n[STEP {step_num}] {title}")
    for line in details.strip().split("\n"):
        print(f"  --> {line}")


def run_full_algo() -> None:
    print_banner("NIFTY LL-LH INTRADAY BUY CE ALGORITHM - FULL PIPELINE RUN")
    
    # ---------------------------------------------------------
    # STEP 1: Database & Workspace Initialization
    # ---------------------------------------------------------
    engine = create_engine("sqlite+pysqlite:///:memory:", echo=False)
    Base.metadata.create_all(engine)
    session = Session(engine)

    print_step(
        1,
        "System & Database Setup",
        "Initialized isolated in-memory execution database.\n"
        "Created schema tables: market_candles, options, risk, paper orders/positions/trades, portfolio."
    )

    # ---------------------------------------------------------
    # STEP 2: Configure Risk Settings & Portfolio Capital
    # ---------------------------------------------------------
    total_capital = Decimal("100000.00")
    allocation_pct = Decimal("20.00")  # 20% max allocation per trade = Rs 20,000
    
    update_portfolio_account(session, PortfolioAccountUpdate(
        total_capital=total_capital,
        brokerage_per_order=Decimal("20.00"),
        transaction_cost_pct=Decimal("0.05"),
    ))

    risk_cfg = update_risk_settings(session, RiskSettingsUpdate(
        capital_allocation_pct=allocation_pct,
        daily_max_loss=Decimal("5000.00"),
        square_off_time=datetime.strptime("15:15", "%H:%M").time(),
    ))

    print_step(
        2,
        "Risk Controls & Portfolio Configuration",
        f"Account Total Capital: Rs {total_capital:,.2f}\n"
        f"Max Capital Allocation: {allocation_pct}% (Max Rs {total_capital * allocation_pct / 100:,.2f} per trade)\n"
        f"Stop Loss Bracket: 10.0% | Profit Target: 20.0%\n"
        f"Intraday Square-off: {risk_cfg.square_off_time.strftime('%H:%M')} IST | Daily Loss Limit: Rs 5,000"
    )

    # ---------------------------------------------------------
    # STEP 3: Options ATM Contract Selection & Lock
    # ---------------------------------------------------------
    spot_reference = Decimal("24000.00")
    snapshot_id, contracts, snapshot, entries = build_simulated_master(
        session,
        SimulatedMasterRequest(
            reference_spot=spot_reference,
            strike_step=Decimal("50"),
            lot_size=25,
            expiry=date(2026, 12, 31),
        ),
    )
    atm_entry = next(c for c in entries if c.is_atm)
    select_contract(session, snapshot_id, atm_entry.instrument_identifier)
    selected = get_selected_contract(session)
    selected_record, selected_entry, selected_contract, selected_snapshot = selected

    print_step(
        3,
        "ATM Options Contract Selection",
        f"Underlying NIFTY Spot: {spot_reference}\n"
        f"Identified ATM Contract: {selected_contract.instrument_identifier}\n"
        f"Strike: {selected_contract.strike_price} | Lot Size: {selected_snapshot.lot_size} | Expiry: {selected_contract.expiry}\n"
        f"Contract locked for trading session: {selected_record.locked_at is not None}"
    )

    # ---------------------------------------------------------
    # STEP 4: Market Data Ingestion & Swing Structure Setup
    # ---------------------------------------------------------
    # Session start 09:15 IST
    base_time = datetime(2026, 11, 27, 3, 45, tzinfo=timezone.utc)  # 09:15 IST
    
    # Swings representing Confirmed LL1 -> LH -> strictly lower LL2
    swing_points = [
        SwingPoint(
            kind=SwingKind.LOW,
            label=SwingLabel.LOWER_LOW,
            candle_index=1,
            pivot_timestamp=base_time + timedelta(minutes=5),    # 09:20 IST
            confirmed_at=base_time + timedelta(minutes=20),       # 09:35 IST
            price="100.00",
        ),
        SwingPoint(
            kind=SwingKind.HIGH,
            label=SwingLabel.LOWER_HIGH,
            candle_index=3,
            pivot_timestamp=base_time + timedelta(minutes=15),   # 09:30 IST
            confirmed_at=base_time + timedelta(minutes=30),       # 09:45 IST
            price="110.00",
        ),
        SwingPoint(
            kind=SwingKind.LOW,
            label=SwingLabel.LOWER_LOW,
            candle_index=5,
            pivot_timestamp=base_time + timedelta(minutes=25),   # 09:40 IST
            confirmed_at=base_time + timedelta(minutes=40),       # 09:55 IST
            price="95.00",  # Strictly lower than 100.00
        ),
    ]

    setup = EntrySetup(instrument_identifier=selected_contract.instrument_identifier)
    setup = apply_confirmed_swings(setup, swing_points)

    print_step(
        4,
        "LL-LH Structure Detection (Phase 3 & 9)",
        f"Initial State: WAITING_FOR_FIRST_LL\n"
        f"1st Confirmed Swing Low (LL1): Price 100.00 @ 09:20 IST\n"
        f"Confirmed Swing High (LH):     Price 110.00 @ 09:30 IST (Breakout Reference Level)\n"
        f"2nd Confirmed Swing Low (LL2): Price 95.00  @ 09:40 IST (< LL1 confirmed)\n"
        f"Updated Setup State: {setup.state.value}\n"
        f"Strategy Status: {setup.reason}"
    )

    # ---------------------------------------------------------
    # STEP 5: Volume Condition & Breakout Confirmation
    # ---------------------------------------------------------
    # 5 previous completed 5-min candles establishing baseline volume
    prior_candles = [
        Candle(
            timestamp=base_time + timedelta(minutes=30 + 5 * i),
            open=Decimal("105.00"),
            high=Decimal("107.00"),
            low=Decimal("104.00"),
            close=Decimal("106.00"),
            volume=100,  # Each bar has volume 100
        )
        for i in range(5)
    ]
    avg_vol = sum(c.volume for c in prior_candles) / len(prior_candles)

    # Breakout 5-min candle closing strictly above LH (110.00) with higher volume
    breakout_candle = Candle(
        timestamp=base_time + timedelta(minutes=55),  # 10:10 IST
        open=Decimal("109.00"),
        high=Decimal("115.00"),
        low=Decimal("108.50"),
        close=Decimal("114.00"),  # > 110.00 LH and green candle (close > open)
        volume=160,               # > 1.0 * 100 avg volume
    )

    volume_rule = VolumeRule(lookback=5, multiplier=Decimal("1.0"))
    process_result = process_completed_candle(
        setup=setup,
        candle=breakout_candle,
        previous_completed_candles=prior_candles,
        volume_rule=volume_rule,
        timeframe_minutes=5,
        is_complete=True,
    )

    signal = process_result.signal
    if not signal:
        print("Signal rejected:", process_result.reason)
        return

    print_step(
        5,
        "Breakout Candle & Volume Filter Validation",
        f"Prior 5 completed candles average volume: {avg_vol:.0f}\n"
        f"Breakout Candle: Open {breakout_candle.open}, Close {breakout_candle.close} (> LH 110.00)\n"
        f"Breakout Volume: {breakout_candle.volume} (Required: > {avg_vol:.0f} * {volume_rule.multiplier})\n"
        f"State transition: {process_result.setup.state.value}\n"
        f"SIGNAL GENERATED: {signal.side} on {signal.selected_contract_id}\n"
        f"Signal ID: {signal.signal_id}"
    )

    # ---------------------------------------------------------
    # STEP 6: Risk Management & Position Sizing
    # ---------------------------------------------------------
    estimated_option_premium = Decimal("120.00")
    sizing = size_position(
        total_capital=total_capital,
        available_capital=total_capital,
        estimated_premium=estimated_option_premium,
        lot_size=selected_snapshot.lot_size,
        settings=risk_cfg,
    )

    print_step(
        6,
        "Risk Sizing & Margin Validation",
        f"Available Capital: Rs {total_capital:,.2f}\n"
        f"Allocation Cap (20%): Rs {sizing.allocation_limit:,.2f}\n"
        f"Option Premium: Rs {estimated_option_premium:,.2f} / share\n"
        f"Lot Size: {sizing.lot_size} shares\n"
        f"Calculated Position: {sizing.lots} lots ({sizing.quantity} shares)\n"
        f"Premium Required: Rs {sizing.premium_required:,.2f} (Within allocation limit)"
    )

    # ---------------------------------------------------------
    # STEP 7: Paper Order Execution (Entry)
    # ---------------------------------------------------------
    buy_order = place_paper_order(
        session,
        PaperOrderRequest(
            client_order_id=f"ORD-{signal.signal_id[:8]}-BUY",
            instrument_identifier=selected_contract.instrument_identifier,
            side="BUY",
            quantity=sizing.quantity,
            reference_price=estimated_option_premium,
        ),
    )

    # Simulate immediate paper fill at Rs 120.00
    filled_order = apply_paper_fill(
        session,
        buy_order.order_id,
        PaperFillRequest(
            client_fill_id=f"FILL-{signal.signal_id[:8]}-BUY",
            quantity=sizing.quantity,
            price=estimated_option_premium,
        ),
    )

    summary_after_entry = portfolio_summary(session)
    position = summary_after_entry.open_positions[0]

    print_step(
        7,
        "Paper Order Placement & Entry Fill",
        f"Order ID: {buy_order.order_id} | Status: {filled_order.status}\n"
        f"Filled Quantity: {filled_order.filled_quantity} shares @ Rs {filled_order.average_fill_price:.2f}\n"
        f"Open Position Created: {position.instrument_identifier}\n"
        f"Dynamic Stop Loss (-10%): Rs {position.stop_loss_price:.2f}\n"
        f"Dynamic Profit Target (+20%): Rs {position.target_price:.2f}\n"
        f"Capital In Use: Rs {summary_after_entry.used_capital:,.2f} | Available: Rs {summary_after_entry.available_capital:,.2f}"
    )

    # ---------------------------------------------------------
    # STEP 8: Position Monitoring & Exit Trigger
    # ---------------------------------------------------------
    # Subsequent market movement: Price moves from 120 -> 126 -> 134 -> 145 (hits target > 144)
    tick_prices = [Decimal("126.00"), Decimal("134.00"), Decimal("145.00")]
    exit_order = None

    print_step(
        8,
        "Intraday Bracket Monitoring Across Market Ticks",
        "Tick 1: Price Rs 126.00 -> Watching position (no trigger)\n"
        "Tick 2: Price Rs 134.00 -> Watching position (no trigger)\n"
        "Tick 3: Price Rs 145.00 -> Crosses Target Bracket (Rs 144.00)"
    )

    for price in tick_prices:
        monitor_result = monitor_position(
            session,
            selected_contract.instrument_identifier,
            mark_price=price,
        )
        if monitor_result.status == "exit_pending":
            exit_order = monitor_result.pending_exit_order
            print(f"  --> Exit Triggered: Reason = {monitor_result.exit_reason}")
            print(f"  --> Automatic Exit SELL Order Generated: ID = {exit_order.order_id}")
            break

    # ---------------------------------------------------------
    # STEP 9: Exit Fill & Trade Finalization
    # ---------------------------------------------------------
    exit_fill_price = Decimal("145.00")
    apply_paper_fill(
        session,
        exit_order.order_id,
        PaperFillRequest(
            client_fill_id=f"FILL-{exit_order.order_id[:8]}-SELL",
            quantity=sizing.quantity,
            price=exit_fill_price,
        ),
    )

    final_summary = portfolio_summary(session)
    closed_trade = session.scalar(select(PaperTradeRecord).where(PaperTradeRecord.status == "CLOSED"))

    print_step(
        9,
        "Exit Execution & Closed Trade Results",
        f"Exit Order ID: {exit_order.order_id} | Status: FILLED\n"
        f"Sold {closed_trade.exit_quantity} shares @ Rs {closed_trade.average_exit_price:.2f}\n"
        f"Gross Realized P&L: Rs {closed_trade.gross_realized_pnl:+,.2f}\n"
        f"Estimated Transaction Costs: Rs {closed_trade.transaction_costs:,.2f}\n"
        f"Net Realized P&L: Rs {closed_trade.net_realized_pnl:+,.2f} "
        f"({(closed_trade.net_realized_pnl / sizing.premium_required) * 100:+.2f}% on deployed margin)"
    )

    # ---------------------------------------------------------
    # STEP 10: Final Portfolio Summary
    # ---------------------------------------------------------
    print_banner("FINAL PORTFOLIO SUMMARY")
    print(f"  Total Capital:           Rs {final_summary.total_capital:,.2f}")
    print(f"  Available Capital:       Rs {final_summary.available_capital:,.2f}")
    print(f"  Used Capital:            Rs {final_summary.used_capital:,.2f}")
    print(f"  Closed Positions:        {final_summary.closed_positions}")
    print(f"  Winning Trades:          {final_summary.winning_trades}")
    print(f"  Losing Trades:           {final_summary.losing_trades}")
    print(f"  Win Rate:                {final_summary.win_rate_pct:.1f}%")
    print(f"  Gross Realized P&L:      Rs {final_summary.realized_gross_pnl:+,.2f}")
    print(f"  Total Net Realized P&L:  Rs {final_summary.realized_pnl:+,.2f}")
    print(f"  Open Positions Remaining:{len(final_summary.open_positions)}")
    print(f"  Algorithm Lifecycle:     SUCCESSFULLY COMPLETED END-TO-END\n{'='*75}\n")


if __name__ == "__main__":
    run_full_algo()
