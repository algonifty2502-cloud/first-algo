import pytest
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.broker.base import BrokerFunds, BrokerPosition, BrokerConnectionStatus, BrokerType, ExecutionMode
from app.broker.registry import multi_broker_registry
from app.db import Base
from app.options.models import (
    OptionContractRecord,
    OptionMasterEntryRecord,
    OptionMasterSnapshotRecord,
    SelectedInstrumentRecord,
)
from app.readiness.models import CheckStatus, OverallStatus
from app.readiness.service import live_readiness_service
from app.risk.models import RiskSettingsRecord


@pytest.fixture
def test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()


def test_readiness_evaluates_all_20_checks(test_db):
    report = live_readiness_service.evaluate_readiness(test_db, user_id="test-user")
    assert len(report.checks) == 20
    assert report.summary.total_checks == 20
    # In default test state without live market data & broker auth, activation MUST be blocked
    assert report.can_enable_live is False
    assert report.overall_status in (OverallStatus.BLOCKED, OverallStatus.FAILING)
    assert report.blockers_count > 0

    codes = [c.code for c in report.checks]
    expected_codes = [
        "CHECK_01_NEON_DATABASE",
        "CHECK_02_MARKET_DATA_API",
        "CHECK_03_CANDLE_VALIDATION",
        "CHECK_04_LL_LH_STRATEGY",
        "CHECK_05_VOLUME_RULE",
        "CHECK_06_CONTRACT_SELECTION",
        "CHECK_07_TOKEN_VALIDITY",
        "CHECK_08_RISK_BRACKETS",
        "CHECK_09_CAPITAL_MAX_LOSS",
        "CHECK_10_BROKER_AUTH",
        "CHECK_11_BROKER_FUNDS_MARGIN",
        "CHECK_12_ORDER_CAPABILITY",
        "CHECK_13_FILL_HANDLING",
        "CHECK_14_POSITION_RECONCILIATION",
        "CHECK_15_ONE_POSITION_GUARD",
        "CHECK_16_EMERGENCY_STOP",
        "CHECK_17_SQUARE_OFF_1515",
        "CHECK_18_RESTART_RECOVERY",
        "CHECK_19_JWT_AUTH_ISOLATION",
        "CHECK_20_AUDIT_LOGGING_SECRETS",
    ]
    for exp in expected_codes:
        assert exp in codes, f"Missing readiness check: {exp}"


def test_readiness_fails_on_emergency_stop(test_db):
    test_db.add(RiskSettingsRecord(emergency_stop=True, user_id="test-user"))
    test_db.commit()

    report = live_readiness_service.evaluate_readiness(test_db, user_id="test-user")
    emergency_check = next(c for c in report.checks if c.code == "CHECK_16_EMERGENCY_STOP")
    assert emergency_check.status == CheckStatus.FAIL
    assert report.overall_status == OverallStatus.FAILING
    assert report.can_enable_live is False


def test_readiness_detects_expired_contract(test_db):
    expired = date.today() - timedelta(days=5)
    contract = OptionContractRecord(
        instrument_identifier="NIFTY26NOV24000CE",
        underlying="NIFTY",
        segment="OPTIONS",
        option_type="CE",
        strike_price=Decimal("24000"),
        expiry=expired,
        source="live",
    )
    snapshot = OptionMasterSnapshotRecord(
        user_id="test-user",
        snapshot_id="test-snap",
        reference_spot=Decimal("24000"),
        strike_step=Decimal("50"),
        lot_size=25,
        expiry=expired,
    )
    entry = OptionMasterEntryRecord(
        user_id="test-user",
        snapshot_id="test-snap",
        instrument_identifier="NIFTY26NOV24000CE",
        is_atm=True,
    )
    selected = SelectedInstrumentRecord(
        user_id="test-user",
        session_date=date.today(),
        snapshot_id="test-snap",
        instrument_identifier="NIFTY26NOV24000CE",
    )
    test_db.add(contract)
    test_db.add(snapshot)
    test_db.add(entry)
    test_db.add(selected)
    test_db.commit()

    report = live_readiness_service.evaluate_readiness(test_db, user_id="test-user")
    token_check = next(c for c in report.checks if c.code == "CHECK_07_TOKEN_VALIDITY")
    assert token_check.status == CheckStatus.FAIL
    assert "expired" in token_check.summary.lower()


def test_readiness_continuous_monitor(test_db):
    status = live_readiness_service.continuous_monitor(test_db, user_id="test-user")
    assert isinstance(status.healthy, bool)
    assert "connected" in status.market_data
    assert "healthy" in status.database
    assert "broker" in status.broker
    assert "open_count" in status.positions
    assert "emergency_stop" in status.risk


def test_live_trading_activation_blocked_by_readiness_gate(test_db):
    from fastapi import HTTPException
    from app.broker.routes import enable_live_trading, EnableLiveTradingRequest
    
    # Attempting to enable live trading when critical checks are blocked
    with pytest.raises(HTTPException) as exc_info:
        enable_live_trading(EnableLiveTradingRequest(confirmation=True), db=test_db)
    assert exc_info.value.status_code == 409
    assert "Readiness Gate" in str(exc_info.value.detail)
    assert multi_broker_registry.execution_mode == ExecutionMode.PAPER

