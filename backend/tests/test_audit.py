from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.audit.service import read_events, record_event
from app.db import Base


def test_audit_events_are_queryable_by_category_and_newest_first() -> None:
    engine = create_engine("sqlite+pysqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            record_event(session, category="risk", event="settings_updated", message="Risk settings changed")
            record_event(session, category="paper_execution", event="order_pending", message="Paper BUY is pending")
            record_event(session, category="risk", event="kill_switch", message="Emergency stop activated", severity="WARNING")
            session.commit()

            newest = read_events(session, limit=2)
            risk_only = read_events(session, limit=10, category="risk")
    finally:
        engine.dispose()

    assert [entry.event for entry in newest] == ["kill_switch", "order_pending"]
    assert [entry.event for entry in risk_only] == ["kill_switch", "settings_updated"]
    assert risk_only[0].severity == "WARNING"
