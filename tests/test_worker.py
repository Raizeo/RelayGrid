from datetime import datetime, timedelta, timezone
from random import Random

import httpx
from sqlalchemy import select

from app.db.models import DeliveryAttempt, Event
from app.worker import main as worker


def make_event(factory, **values):
    with factory() as db:
        event = Event(event_type="test.event", payload={"value": 1}, **values)
        db.add(event)
        db.commit()
        db.refresh(event)
        return event.id


def test_claim_and_successful_delivery_are_recorded(database, monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    event_id = make_event(database)
    claimed = worker.claim_events()
    assert len(claimed) == 1
    assert claimed[0][0] == event_id

    transport = httpx.MockTransport(lambda request: httpx.Response(204))
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)

    with database() as db:
        event = db.get(Event, event_id)
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert event.status == "delivered"
        assert event.attempts == 1
        assert event.delivered_at is not None
        assert attempt.status == "delivered"
        assert attempt.response_status == 204
        assert attempt.duration_ms is not None


def test_transient_failure_schedules_jittered_retry(database, monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 3)
    event_id = make_event(database)
    claimed = worker.claim_events()
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)

    with database() as db:
        event = db.get(Event, event_id)
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert event.status == "retry_scheduled"
        assert event.next_attempt_at is not None
        assert attempt.status == "retry_scheduled"
        assert attempt.response_status == 503
        assert attempt.next_retry_at == event.next_attempt_at
    assert worker.retry_delay(1, Random(4)) >= worker.BACKOFF_BASE * 0.5


def test_permanent_failure_dead_letters_event(database, monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    event_id = make_event(database)
    claimed = worker.claim_events()
    transport = httpx.MockTransport(lambda request: httpx.Response(400))
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)
    with database() as db:
        assert db.get(Event, event_id).status == "failed"
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert attempt.status == "failed"
        assert attempt.response_status == 400


def test_retryable_failure_at_attempt_limit_dead_letters_event(database, monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 1)
    event_id = make_event(database)
    claimed = worker.claim_events()
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)
    with database() as db:
        assert db.get(Event, event_id).status == "failed"
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert attempt.status == "failed"
        assert attempt.response_status == 503


def test_expired_worker_lease_is_reclaimed_with_attempt_history(database, monkeypatch):
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 5)
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 3)
    event_id = make_event(
        database,
        status="processing",
        attempts=1,
        processing_started_at=datetime.now(timezone.utc) - timedelta(seconds=10),
    )
    with database() as db:
        db.add(DeliveryAttempt(event_id=event_id, attempt_number=1, status="processing"))
        db.commit()

    claimed = worker.claim_events()
    assert len(claimed) == 1
    with database() as db:
        attempts = db.scalars(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id).order_by(DeliveryAttempt.attempt_number)).all()
        event = db.get(Event, event_id)
        assert [attempt.status for attempt in attempts] == ["interrupted", "processing"]
        assert event.attempts == 2
        assert event.status == "processing"


def test_exhausted_event_after_worker_crash_becomes_failed(database, monkeypatch):
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 5)
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 1)
    event_id = make_event(
        database,
        status="processing",
        attempts=1,
        processing_started_at=datetime.now(timezone.utc) - timedelta(seconds=10),
    )
    claimed = worker.claim_events()
    assert claimed == []
    with database() as db:
        assert db.get(Event, event_id).status == "failed"


def test_retry_scheduled_event_is_claimed_when_due(database, monkeypatch):
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 3)
    event_id = make_event(
        database,
        status="retry_scheduled",
        attempts=1,
        next_attempt_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    claimed = worker.claim_events()
    assert len(claimed) == 1
    assert claimed[0][0] == event_id


def test_connection_error_is_recorded_as_retryable(database, monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    event_id = make_event(database)
    claimed = worker.claim_events()
    transport = httpx.MockTransport(lambda request: (_ for _ in ()).throw(httpx.ConnectError("offline")))
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)
    with database() as db:
        event = db.get(Event, event_id)
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert event.status == "retry_scheduled"
        assert "ConnectError" in attempt.error
