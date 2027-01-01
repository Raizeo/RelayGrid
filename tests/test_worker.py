from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
from pathlib import Path
from random import Random

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.db.models import DeliveryAttempt, Event, RetryReservation
from app.metrics import RETRY_BUDGET_DEFERRED_RETRIES, RETRY_BUDGET_EXHAUSTED_TOTAL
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
        assert event.error_code is None
        assert attempt.status == "delivered"
        assert attempt.error_code is None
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
        assert attempt.error_code == "http_5xx_server"
        assert event.error_code == "http_5xx_server"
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
        event = db.get(Event, event_id)
        assert event.status == "failed"
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert attempt.status == "failed"
        assert attempt.response_status == 400
        assert attempt.error_code == "http_4xx_client"
        assert event.error_code == "http_4xx_client"


def test_retryable_failure_at_attempt_limit_dead_letters_event(database, monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 1)
    event_id = make_event(database)
    claimed = worker.claim_events()
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)
    with database() as db:
        event = db.get(Event, event_id)
        assert event.status == "failed"
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert attempt.status == "failed"
        assert attempt.response_status == 503
        assert attempt.error_code == "http_5xx_server"
        assert event.error_code == "max_attempts_exhausted"


def test_terminal_event_retention_uses_status_specific_age_and_preserves_live_work(database, monkeypatch):
    monkeypatch.setattr(worker, "EVENT_RETENTION_DAYS", 30)
    now = datetime(2026, 12, 30, tzinfo=timezone.utc)
    cutoff = now - timedelta(days=30)
    old = now - timedelta(days=45)
    recent = now - timedelta(days=2)

    make_event(database, status="delivered", delivered_at=old)
    make_event(database, status="delivered", delivered_at=cutoff)
    failed_by_attempt = make_event(database, status="failed", created_at=now)
    make_event(database, status="failed", created_at=old)
    failed_recent_attempt = make_event(database, status="failed", created_at=old)
    pending = make_event(database, status="pending", created_at=old)
    retry_scheduled = make_event(database, status="retry_scheduled", created_at=old, next_attempt_at=old)
    processing = make_event(database, status="processing", created_at=old, processing_started_at=now)

    with database() as db:
        for event_id, completed_at in (
            (failed_by_attempt, old),
            (failed_recent_attempt, recent),
        ):
            db.add(
                DeliveryAttempt(
                    event_id=event_id,
                    attempt_number=1,
                    status="failed",
                    started_at=completed_at - timedelta(seconds=1),
                    completed_at=completed_at,
                )
            )
        db.commit()

    assert worker.cleanup_terminal_events(now=now, batch_size=20) == 4
    with database() as db:
        remaining = set(db.scalars(select(Event.id)))
        assert remaining == {failed_recent_attempt, pending, retry_scheduled, processing}
        assert set(db.scalars(select(DeliveryAttempt.event_id))) == {failed_recent_attempt}
    claimed = worker.claim_events(now=now)
    assert {event_id for event_id, _attempt_id in claimed} == {pending, retry_scheduled}


def test_terminal_event_retention_is_bounded_and_releases_deleted_idempotency_key(database, monkeypatch):
    monkeypatch.setattr(worker, "EVENT_RETENTION_DAYS", 30)
    now = datetime(2026, 12, 30, tzinfo=timezone.utc)
    old = now - timedelta(days=31)
    retained_id = make_event(
        database,
        status="delivered",
        delivered_at=old - timedelta(days=2),
        idempotency_key="retention-key",
    )
    make_event(database, status="failed", created_at=old)
    make_event(database, status="delivered", delivered_at=old)
    with database() as db:
        db.add(
            DeliveryAttempt(
                event_id=retained_id,
                attempt_number=1,
                status="delivered",
                started_at=old - timedelta(seconds=1),
                completed_at=old,
            )
        )
        db.commit()

    assert worker.cleanup_terminal_events(now=now, batch_size=2) == 2
    with database() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == 1
        assert db.scalar(select(func.count()).select_from(DeliveryAttempt)) == 0
        assert db.get(Event, retained_id) is None
        replacement = Event(
            event_type="test.event",
            payload={"value": 2},
            idempotency_key="retention-key",
        )
        db.add(replacement)
        db.commit()
        assert db.get(Event, replacement.id) is not None


def test_terminal_event_retention_can_be_disabled(monkeypatch):
    monkeypatch.setattr(worker, "EVENT_RETENTION_DAYS", 0)
    assert worker.cleanup_terminal_events() == 0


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
        assert [attempt.error_code for attempt in attempts] == ["lease_expired", None]
        assert event.error_code == "lease_expired"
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
        event = db.get(Event, event_id)
        assert event.status == "failed"
        assert event.error_code == "max_attempts_exhausted"
        assert event.processing_started_at is None
        assert event.next_attempt_at is None


def test_reclaim_interrupts_all_stale_processing_attempts(database, monkeypatch):
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 5)
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 4)
    old = datetime.now(timezone.utc) - timedelta(seconds=30)
    event_id = make_event(database, status="processing", attempts=2, processing_started_at=old)
    with database() as db:
        db.add_all(
            [
                DeliveryAttempt(event_id=event_id, attempt_number=1, status="processing", started_at=old),
                DeliveryAttempt(event_id=event_id, attempt_number=2, status="processing", started_at=old),
            ]
        )
        db.commit()

    claimed = worker.claim_events()
    assert len(claimed) == 1
    with database() as db:
        attempts = db.scalars(
            select(DeliveryAttempt)
            .where(DeliveryAttempt.event_id == event_id)
            .order_by(DeliveryAttempt.attempt_number)
        ).all()
        assert [attempt.status for attempt in attempts] == ["interrupted", "interrupted", "processing"]
        assert [attempt.error_code for attempt in attempts] == ["lease_expired", "lease_expired", None]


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
        assert attempt.error_code == "connect_error"
        assert event.error_code == "connect_error"


class TrackingStream(httpx.SyncByteStream):
    def __init__(self, chunks, error_after=None):
        self._chunks = list(chunks)
        self._error_after = error_after
        self.bytes_yielded = 0
        self.exhausted = False
        self.closed = False

    def __iter__(self):
        for index, chunk in enumerate(self._chunks):
            if self._error_after is not None and index >= self._error_after[0]:
                raise self._error_after[1]
            self.bytes_yielded += len(chunk)
            yield chunk
        self.exhausted = True

    def close(self):
        self.closed = True


def test_streaming_oversized_response_is_delivered_without_full_read(database, monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "DELIVERY_MAX_RESPONSE_BYTES", 1024)
    event_id = make_event(database)
    claimed = worker.claim_events()

    stream = TrackingStream([b"x" * 1024 for _ in range(100)])
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)

    assert stream.closed is True
    assert stream.exhausted is False
    assert stream.bytes_yielded == 1024

    with database() as db:
        event = db.get(Event, event_id)
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert event.status == "delivered"
        assert event.delivered_at is not None
        assert attempt.status == "delivered"
        assert attempt.response_status == 200
        assert attempt.duration_ms is not None
        assert attempt.error is None


@pytest.mark.parametrize(
    ("status_code", "expected_status"),
    [
        (200, "delivered"),
        (204, "delivered"),
        (302, "failed"),
        (400, "failed"),
        (408, "retry_scheduled"),
        (425, "retry_scheduled"),
        (429, "retry_scheduled"),
        (503, "retry_scheduled"),
    ],
)
def test_streaming_status_classification_and_stream_closure(database, monkeypatch, status_code, expected_status):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "DELIVERY_MAX_RESPONSE_BYTES", 512)
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 3)
    event_id = make_event(database)
    claimed = worker.claim_events()

    stream = TrackingStream([b"z" * 512 for _ in range(10)])
    transport = httpx.MockTransport(lambda request: httpx.Response(status_code, stream=stream))
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)

    assert stream.closed is True
    assert stream.bytes_yielded <= 512
    with database() as db:
        event = db.get(Event, event_id)
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert event.status == expected_status
        assert attempt.status == expected_status
        assert attempt.response_status == status_code


def test_streaming_response_closed_when_drain_raises(database, monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "DELIVERY_MAX_RESPONSE_BYTES", 4096)
    event_id = make_event(database)
    claimed = worker.claim_events()

    stream = TrackingStream(
        [b"ok-", b"slow"],
        error_after=(1, httpx.ReadTimeout("slow body")),
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)

    assert stream.closed is True
    assert stream.exhausted is False
    with database() as db:
        event = db.get(Event, event_id)
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert event.status == "delivered"
        assert attempt.status == "delivered"
        assert attempt.response_status == 200
        assert attempt.error is None


def test_slow_response_headers_timeout_is_retryable(database, monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 3)
    event_id = make_event(database)
    claimed = worker.claim_events()

    def timeout_handler(request):
        raise httpx.ReadTimeout("timed out waiting for headers", request=request)

    transport = httpx.MockTransport(timeout_handler)
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)

    with database() as db:
        event = db.get(Event, event_id)
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert event.status == "retry_scheduled"
        assert attempt.status == "retry_scheduled"
        assert attempt.response_status is None
        assert "ReadTimeout" in attempt.error


def test_small_response_is_drained_for_reuse_and_oversized_closes_without_leak(database, monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "DELIVERY_MAX_RESPONSE_BYTES", 256)

    small_stream = TrackingStream([b'{"ok":true}'])
    oversized_stream = TrackingStream([b"a" * 256 for _ in range(5)])
    followup_stream = TrackingStream([b'{"ok":true}'])
    streams = iter([small_stream, oversized_stream, followup_stream])

    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=next(streams)))
    limits = httpx.Limits(max_connections=1, max_keepalive_connections=1)
    with httpx.Client(transport=transport, limits=limits) as client:
        for _ in range(3):
            make_event(database)
            claimed = worker.claim_events()
            worker.deliver_event(*claimed[0], client=client)

    assert small_stream.closed is True
    assert small_stream.exhausted is True
    assert oversized_stream.closed is True
    assert oversized_stream.exhausted is False
    assert oversized_stream.bytes_yielded == 256
    assert followup_stream.closed is True
    assert followup_stream.exhausted is True


def test_response_body_is_never_logged_or_persisted(database, monkeypatch, caplog):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "DELIVERY_MAX_RESPONSE_BYTES", 4096)
    secret = "SECRET_RESPONSE_BODY_MARKER_12345"

    with caplog.at_level(logging.DEBUG):
        for status_code in (200, 500, 400):
            event_id = make_event(database)
            claimed = worker.claim_events()
            transport = httpx.MockTransport(
                lambda request, code=status_code: httpx.Response(code, content=secret.encode())
            )
            with httpx.Client(transport=transport) as client:
                worker.deliver_event(*claimed[0], client=client)

            with database() as db:
                event = db.get(Event, event_id)
                attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
                assert secret not in (event.last_error or "")
                assert secret not in (attempt.error or "")

    assert secret not in caplog.text


@pytest.mark.parametrize("status_code", [429, 503])
def test_retry_after_delay_seconds_schedules_at_least_upstream_delay(database, monkeypatch, status_code):
    from email.utils import format_datetime

    fixed_now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(worker, "datetime", FixedDateTime)
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 3)
    monkeypatch.setattr(worker, "retry_delay", lambda _attempt: 5.0)
    monkeypatch.setattr(worker, "RETRY_AFTER_MAX_SECONDS", 3600.0)
    monkeypatch.setattr(worker, "_db_now", lambda _db: fixed_now)

    event_id = make_event(database)
    claimed = worker.claim_events(now=fixed_now)
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(status_code, headers={"Retry-After": "120"})
    )
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)

    expected = fixed_now + timedelta(seconds=120)
    with database() as db:
        event = db.get(Event, event_id)
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert event.status == "retry_scheduled"
        assert worker.aware_utc(event.next_attempt_at) == expected
        assert worker.aware_utc(attempt.next_retry_at) == expected

    # Not due before upstream Retry-After, due at exact timestamp.
    assert worker.claim_events(now=expected - timedelta(seconds=1)) == []
    assert len(worker.claim_events(now=expected)) == 1

    # Verify HTTP-date format parses identically and ignores past/malformed values.
    http_date = format_datetime(fixed_now + timedelta(seconds=90), usegmt=True)
    assert worker.parse_retry_after(http_date, fixed_now) == fixed_now + timedelta(seconds=90)
    assert worker.parse_retry_after("999999999", fixed_now) == fixed_now + timedelta(seconds=3600)
    assert worker.parse_retry_after("-10", fixed_now) is None
    assert worker.parse_retry_after("0", fixed_now) is None
    assert worker.parse_retry_after("not-a-date", fixed_now) is None
    assert worker.parse_retry_after(format_datetime(fixed_now - timedelta(seconds=5), usegmt=True), fixed_now) is None


def test_retry_after_shorter_than_backoff_keeps_backoff_and_ignores_terminal(database, monkeypatch):
    fixed_now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(worker, "datetime", FixedDateTime)
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 2)
    monkeypatch.setattr(worker, "retry_delay", lambda _attempt: 30.0)
    monkeypatch.setattr(worker, "_db_now", lambda _db: fixed_now)

    event_id = make_event(database)
    claimed = worker.claim_events(now=fixed_now)
    transport = httpx.MockTransport(lambda _request: httpx.Response(503, headers={"Retry-After": "5"}))
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)

    with database() as db:
        event = db.get(Event, event_id)
        assert worker.aware_utc(event.next_attempt_at) == fixed_now + timedelta(seconds=30)

    # Non-retryable 400 with Retry-After must remain terminal.
    bad_event_id = make_event(database)
    claimed = worker.claim_events(now=fixed_now)
    bad_transport = httpx.MockTransport(lambda _request: httpx.Response(400, headers={"Retry-After": "60"}))
    with httpx.Client(transport=bad_transport) as client:
        worker.deliver_event(*claimed[0], client=client)

    with database() as db:
        bad_event = db.get(Event, bad_event_id)
        assert bad_event.status == "failed"
        assert bad_event.next_attempt_at is None


def test_claim_events_clears_next_attempt_at_when_reclaiming_retry_scheduled(database):
    now = datetime.now(timezone.utc)
    event_id = make_event(
        database,
        status="retry_scheduled",
        attempts=1,
        next_attempt_at=now - timedelta(seconds=5),
    )

    claimed = worker.claim_events(now=now)
    assert len(claimed) == 1
    assert claimed[0][0] == event_id

    with database() as db:
        event = db.get(Event, event_id)
        assert event.status == "processing"
        assert event.processing_started_at is not None
        assert event.next_attempt_at is None


def test_timestamp_invariants_reject_invalid_event_and_attempt_states(database):
    now = datetime.now(timezone.utc)
    invalid_events = [
        {"status": "pending", "processing_started_at": now},
        {"status": "pending", "next_attempt_at": now},
        {"status": "pending", "delivered_at": now},
        {"status": "processing"},
        {"status": "processing", "processing_started_at": now, "next_attempt_at": now},
        {"status": "processing", "processing_started_at": now, "delivered_at": now},
        {"status": "retry_scheduled"},
        {"status": "retry_scheduled", "next_attempt_at": now, "processing_started_at": now},
        {"status": "retry_scheduled", "next_attempt_at": now, "delivered_at": now},
        {"status": "delivered"},
        {"status": "delivered", "delivered_at": now, "processing_started_at": now},
        {"status": "delivered", "delivered_at": now, "next_attempt_at": now},
        {"status": "failed", "processing_started_at": now},
        {"status": "failed", "next_attempt_at": now},
        {"status": "failed", "delivered_at": now},
        {"status": "unknown"},
    ]
    for kwargs in invalid_events:
        with pytest.raises(IntegrityError):
            with database() as db:
                db.add(Event(event_type="test.invalid", payload={}, **kwargs))
                db.commit()

    valid_event_id = make_event(database)
    invalid_attempts = [
        {"status": "processing", "started_at": now, "completed_at": now},
        {"status": "processing", "started_at": now, "next_retry_at": now},
        {"status": "retry_scheduled", "started_at": now, "next_retry_at": now},
        {"status": "retry_scheduled", "started_at": now, "completed_at": now},
        {
            "status": "retry_scheduled",
            "started_at": now,
            "completed_at": now - timedelta(seconds=1),
            "next_retry_at": now + timedelta(seconds=5),
        },
        {
            "status": "retry_scheduled",
            "started_at": now,
            "completed_at": now + timedelta(seconds=5),
            "next_retry_at": now + timedelta(seconds=1),
        },
        {"status": "delivered", "started_at": now},
        {"status": "delivered", "started_at": now, "completed_at": now - timedelta(seconds=1)},
        {"status": "delivered", "started_at": now, "completed_at": now, "next_retry_at": now},
        {"status": "failed", "started_at": now},
        {"status": "interrupted", "started_at": now},
        {"status": "unknown", "started_at": now, "completed_at": now},
    ]
    for idx, kwargs in enumerate(invalid_attempts, start=1):
        with pytest.raises(IntegrityError):
            with database() as db:
                db.add(DeliveryAttempt(event_id=valid_event_id, attempt_number=idx, **kwargs))
                db.commit()


def test_signature_matches_known_vector_and_rejects_changed_body():
    body = b'{"id":"00000000-0000-0000-0000-000000000001","event_type":"user.created","payload":{"name":"Asha"}}'
    secret = "example-secret-not-for-production"
    expected = "sha256=2dbd00e7210f1d4ca52f1f797b69fa4ae5cf620e5d27b7f0f2179dfd2b2deab3"

    assert worker.sign_body(body, secret) == expected
    assert not hmac.compare_digest(worker.sign_body(body + b" ", secret), expected)


def test_readme_verification_example_runs():
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    section = readme.split("### Verify a signature", 1)[1]
    exec(section.split("```python\n", 1)[1].split("```", 1)[0], {})


@pytest.mark.parametrize("secret", ["test-signing-secret", None])
def test_delivery_signs_exact_bytes_only_when_configured(database, monkeypatch, caplog, secret):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "DELIVERY_SIGNING_SECRET", secret)
    with database() as db:
        event = Event(event_type="test.event", payload={"name": "Zo\u00eb", "values": [1, 2]})
        db.add(event)
        db.commit()
        event_id = event.id
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(204)

    with caplog.at_level(logging.DEBUG), httpx.Client(transport=httpx.MockTransport(handler)) as client:
        worker.deliver_event(*worker.claim_events()[0], client=client)

    request = requests[0]
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content) == {
        "id": str(event_id),
        "event_type": "test.event",
        "payload": {"name": "Zo\u00eb", "values": [1, 2]},
    }
    if secret is None:
        assert worker.SIGNATURE_HEADER not in request.headers
        return

    signature = request.headers[worker.SIGNATURE_HEADER]
    assert signature == "sha256=" + hmac.new(secret.encode(), request.content, hashlib.sha256).hexdigest()
    assert secret not in caplog.text
    assert signature.removeprefix("sha256=") not in caplog.text


BUDGET_START = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def use_retry_budget(monkeypatch, budget):
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 5)
    monkeypatch.setattr(worker, "RETRY_BUDGET_MAX", budget)
    monkeypatch.setattr(worker, "RETRY_BUDGET_WINDOW", 60.0)
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 3600.0)


def make_retry(factory, age, **values):
    values = {"attempts": 1, "next_attempt_at": BUDGET_START, **values}
    return make_event(factory, status="retry_scheduled", created_at=BUDGET_START - timedelta(hours=age), **values)


def claim_at(seconds, batch_size=10):
    now = BUDGET_START + timedelta(seconds=seconds)
    return [event_id for event_id, _ in worker.claim_events(now=now, batch_size=batch_size)]


def test_retry_budget_window_rolls_and_deferred_retries_keep_their_attempts(database, monkeypatch):
    use_retry_budget(monkeypatch, 2)
    first, second, third, fourth = (make_retry(database, age) for age in (4, 3, 2, 1))
    exhausted = RETRY_BUDGET_EXHAUSTED_TOTAL._value.get()

    assert claim_at(0, batch_size=1) == [first]
    assert claim_at(30, batch_size=1) == [second]
    assert claim_at(59) == []
    assert RETRY_BUDGET_EXHAUSTED_TOTAL._value.get() == exhausted + 1
    with database() as db:
        held = db.get(Event, third)
        assert (held.status, held.attempts) == ("retry_scheduled", 1)
        assert worker.aware_utc(held.next_attempt_at) == BUDGET_START
    # Each slot frees one window after it was taken, not all at a fixed boundary.
    assert claim_at(60) == [third]
    assert claim_at(89) == []
    assert claim_at(90) == [fourth]


def test_retry_budget_keeps_room_for_first_attempts(database, monkeypatch):
    use_retry_budget(monkeypatch, 100)
    retries = [make_retry(database, age) for age in (9, 8, 7, 6, 5, 4)]
    fresh = [make_event(database, created_at=BUDGET_START - timedelta(minutes=age)) for age in (3, 2, 1)]

    assert claim_at(0, batch_size=4) == retries[:2] + fresh[:2]
    # With one first attempt left, retries get the rest of the batch.
    assert claim_at(0, batch_size=4) == retries[2:5] + fresh[2:]


def test_spent_retry_budget_blocks_neither_first_attempts_nor_exhaustion(database, monkeypatch):
    use_retry_budget(monkeypatch, 1)
    held = [make_retry(database, age) for age in (9, 8, 7)]
    out_of_attempts = make_event(
        database,
        status="processing",
        attempts=5,
        created_at=BUDGET_START,
        processing_started_at=BUDGET_START - timedelta(hours=2),
    )
    fresh = [make_event(database, created_at=BUDGET_START) for _ in range(3)]

    assert set(claim_at(0)) == {held[0], *fresh}
    with database() as db:
        assert db.get(Event, out_of_attempts).status == "failed"


def test_retry_budget_never_shortens_retry_after(database, monkeypatch):
    use_retry_budget(monkeypatch, 1)
    later = make_retry(database, 1, next_attempt_at=BUDGET_START + timedelta(seconds=600))

    assert claim_at(599) == []
    assert claim_at(600) == [later]


def test_disabled_retry_budget_reserves_nothing(database, monkeypatch):
    use_retry_budget(monkeypatch, 0)
    ids = [make_retry(database, age) for age in (3, 2, 1)]

    assert claim_at(0) == ids
    with database() as db:
        assert db.scalar(select(func.count()).select_from(RetryReservation)) == 0


def test_retries_waiting_for_budget_are_counted(database, monkeypatch):
    use_retry_budget(monkeypatch, 1)
    monkeypatch.setattr(worker, "_db_now", lambda _db: BUDGET_START)
    for age in (3, 2, 1):
        make_retry(database, age)
    claim_at(0)

    assert worker.refresh_queue_metrics(force=True)
    assert RETRY_BUDGET_DEFERRED_RETRIES._value.get() == 2
