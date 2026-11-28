from datetime import datetime, time, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.audit.models  # noqa: F401
import app.auth.models  # noqa: F401
from app.db import Base
from app.risk.engine import (
    RiskRejected,
    calculate_fill_brackets,
    daily_loss_limit_hit,
    exit_reason,
    size_position,
    square_off_due,
    validate_entry,
)
from app.risk.schemas import RiskSettings, RiskSettingsUpdate
from app.risk.service import read_risk_settings, set_emergency_stop, update_risk_settings


def test_stop_and_target_use_actual_average_fill() -> None:
    brackets = calculate_fill_brackets(Decimal("105"))

    assert brackets.stop_loss_price == Decimal("94.5000")
    assert brackets.target_price == Decimal("126.0000")
    assert exit_reason(Decimal("94.50"), brackets) == "stop_loss"
    assert exit_reason(Decimal("126"), brackets) == "profit_target"
    assert exit_reason(Decimal("110"), brackets) is None
    assert daily_loss_limit_hit(Decimal("-1000"), RiskSettings(daily_max_loss=Decimal("1000")))


def test_sizing_obeys_allocation_available_funds_and_lot_size() -> None:
    result = size_position(
        total_capital=Decimal("10000"),
        available_capital=Decimal("7000"),
        estimated_premium=Decimal("100"),
        lot_size=25,
        settings=RiskSettings(capital_allocation_pct=Decimal("50")),
    )

    assert result.allocation_limit == Decimal("5000.00")
    assert result.lots == 2
    assert result.quantity == 50
    assert result.premium_required == Decimal("5000")
    assert result.margin_required == Decimal("5000")


def test_sizing_requires_configuration_and_one_complete_lot() -> None:
    with pytest.raises(RiskRejected, match="allocation"):
        size_position(Decimal("10000"), Decimal("5000"), Decimal("100"), 50, RiskSettings())
    with pytest.raises(RiskRejected, match="one complete lot"):
        size_position(
            Decimal("10000"),
            Decimal("100"),
            Decimal("100"),
            50,
            RiskSettings(capital_allocation_pct=Decimal("100")),
        )


def test_margin_interface_can_reject_a_premium_affordable_size() -> None:
    class ExternalMarginValidator:
        def required_margin(self, lots: int, lot_size: int, premium: Decimal) -> Decimal:
            return Decimal("10000") * lots

    with pytest.raises(RiskRejected, match="margin validation"):
        size_position(
            Decimal("5000"),
            Decimal("5000"),
            Decimal("10"),
            10,
            RiskSettings(capital_allocation_pct=Decimal("100")),
            ExternalMarginValidator(),
        )


def test_entry_gates_enforce_one_position_daily_loss_and_kill_switch() -> None:
    settings = RiskSettings(
        capital_allocation_pct=Decimal("50"),
        daily_max_loss=Decimal("1000"),
    )
    validate_entry(0, Decimal("-999"), settings)
    with pytest.raises(RiskRejected, match="maximum simultaneous"):
        validate_entry(1, Decimal("0"), settings)
    with pytest.raises(RiskRejected, match="daily maximum loss"):
        validate_entry(0, Decimal("-1000"), settings)
    with pytest.raises(RiskRejected, match="emergency stop"):
        validate_entry(0, Decimal("0"), settings.model_copy(update={"emergency_stop": True}))


def test_square_off_requires_explicit_time_and_timezone() -> None:
    with pytest.raises(RiskRejected, match="must be configured"):
        square_off_due(datetime.now(timezone.utc), None)
    assert square_off_due(
        datetime(2025, 1, 3, 9, 45, tzinfo=timezone.utc),
        RiskSettings().square_off_time,
    ) is True
    assert square_off_due(datetime(2025, 1, 3, 10, 0, tzinfo=timezone.utc), time(15, 25)) is True
    assert square_off_due(datetime(2025, 1, 3, 9, 0, tzinfo=timezone.utc), time(15, 25)) is False


def test_risk_settings_and_emergency_stop_persist() -> None:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            defaults = read_risk_settings(session)
            updated = update_risk_settings(
                session,
                RiskSettingsUpdate(
                    capital_allocation_pct=Decimal("25"),
                    daily_max_loss=Decimal("2500"),
                    square_off_time=time(15, 25),
                ),
            )
            stopped = set_emergency_stop(session, True)
            cleared = set_emergency_stop(session, False)
    finally:
        engine.dispose()

    assert defaults.capital_allocation_pct is None
    assert defaults.square_off_time == time(15, 15)
    assert defaults.stop_loss_pct == 10
    assert defaults.profit_target_pct == 20
    assert updated.capital_allocation_pct == Decimal("25")
    assert updated.daily_max_loss == Decimal("2500")
    assert updated.square_off_time == time(15, 25)
    assert stopped.emergency_stop is True
    assert cleared.emergency_stop is False
