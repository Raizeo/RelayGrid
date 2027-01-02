"""Rules SQLite and PostgreSQL must both enforce, so a SQLite run cannot hide a violation."""
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError

from app.db.models import DeliveryAttempt, Event


def add(factory, row):
    with factory() as db:
        db.add(row)
        db.commit()


def test_sqlite_fixture_enforces_foreign_keys(sqlite):
    with sqlite() as db:
        assert db.scalar(text("PRAGMA foreign_keys")) == 1


def test_delivery_attempt_needs_an_event(database):
    with pytest.raises(IntegrityError, match="(?i)foreign key"):
        add(database, DeliveryAttempt(event_id=uuid4(), attempt_number=1))


def test_event_needs_a_registered_schema_version(database):
    row = Event(event_type="test.event", payload={}, schema_id="missing", schema_version=1)
    with pytest.raises(IntegrityError, match="(?i)foreign key"):
        add(database, row)


@pytest.mark.parametrize("pair", [{"schema_id": "missing"}, {"schema_version": 1}])
def test_event_schema_id_and_version_go_together(database, pair):
    with pytest.raises(IntegrityError, match="ck_events_schema_pair"):
        add(database, Event(event_type="test.event", payload={}, **pair))


def test_deleting_an_event_cascades_to_its_attempts(database):
    with database() as db:
        row = Event(event_type="test.event", payload={})
        db.add(row)
        db.flush()
        db.add(DeliveryAttempt(event_id=row.id, attempt_number=1))
        db.commit()
        event_id = row.id

    attempts = select(func.count()).select_from(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id)
    with database() as db:
        assert db.scalar(attempts) == 1
        # A Core delete, so only the database can remove the attempt.
        db.execute(delete(Event.__table__).where(Event.__table__.c.id == event_id))
        db.commit()
        assert db.scalar(attempts) == 0
