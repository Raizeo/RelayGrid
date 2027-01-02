from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
from pathlib import Path
from random import Random
from threading import Event as SignalEvent, Thread
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.db.models import DeliveryAttempt, Event
from app.worker import main as worker


def make_event(factory, **values):
    with factory() as db:
        event = Event(event_type="test.event", payload={"value": 1}, **values)
        db.add(event)
        db.commit()
        db.refresh(event)
        return event.id


def test_worker_shutdown_drains_inflight_delivery_and_closes_metrics(monkeypatch):
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    started = SignalEvent()
    release = SignalEvent()
    completed = SignalEvent()

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class FakeMetricsServer:
        def __init__(self):
            self.shutdown_called = False
            self.close_called = False

        def shutdown(self):
            self.shutdown_called = True

        def server_close(self):
            self.close_called = True

    server = FakeMetricsServer()

    def deliver(*_args):
        started.set()
        assert release.wait(2)
        completed.set()

    monkeypatch.setattr(worker, "start_worker_metrics_server", lambda: server)
    monkeypatch.setattr(worker, "validate_worker_preflight", lambda: None)
    monkeypatch.setattr(worker, "build_delivery_client", FakeClient)
    monkeypatch.setattr(worker.telemetry, "instrument_client", lambda _client: None)
    monkeypatch.setattr(worker, "claim_events", lambda **_kwargs: [("event", "attempt")])
    monkeypatch.setattr(worker, "deliver_event", deliver)
    worker.stopping.clear()
    worker_thread = Thread(target=worker.run_worker)
    worker_thread.start()

    try:
        assert started.wait(1)
        worker.stopping.set()
        release.set()
        worker_thread.join(1)
        assert not worker_thread.is_alive()
        assert completed.is_set()
        assert server.shutdown_called
        assert server.close_called
    finally:
        release.set()
        worker.stopping.clear()


def test_worker_shutdown_timeout_logs_counts_and_closes_metrics(monkeypatch, caplog):
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    monkeypatch.setattr(worker, "WORKER_SHUTDOWN_GRACE_SECONDS", 0.01)
    started = SignalEvent()
    release = SignalEvent()
    completed = SignalEvent()

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class FakeMetricsServer:
        def __init__(self):
            self.shutdown_called = False
            self.close_called = False

        def shutdown(self):
            self.shutdown_called = True

        def server_close(self):
            self.close_called = True

    server = FakeMetricsServer()

    def deliver(*_args):
        started.set()
        release.wait(2)
        completed.set()

    monkeypatch.setattr(worker, "start_worker_metrics_server", lambda: server)
    monkeypatch.setattr(worker, "validate_worker_preflight", lambda: None)
    monkeypatch.setattr(worker, "build_delivery_client", FakeClient)
    monkeypatch.setattr(worker.telemetry, "instrument_client", lambda _client: None)
    monkeypatch.setattr(worker, "claim_events", lambda **_kwargs: [("event", "attempt")])
    monkeypatch.setattr(worker, "deliver_event", deliver)
    worker.stopping.clear()
    worker_thread = Thread(target=worker.run_worker)
    worker_thread.start()

    try:
        assert started.wait(1)
        with caplog.at_level(logging.WARNING, logger="relaygrid.worker"):
            worker.stopping.set()
            worker_thread.join(1)
        assert not worker_thread.is_alive()
        assert server.shutdown_called
        assert server.close_called
        drain_record = next(
            record for record in caplog.records if record.getMessage() == "worker_shutdown_drain_timeout"
        )
        assert drain_record.completed == 0
        assert drain_record.pending == 1
        assert not hasattr(drain_record, "delivery_url")
        assert "secret" not in drain_record.getMessage()
    finally:
        release.set()
        worker.stopping.clear()
    assert completed.wait(1)


def test_shutdown_drain_cancels_queued_delivery_futures(monkeypatch):
    monkeypatch.setattr(worker, "WORKER_SHUTDOWN_GRACE_SECONDS", 0.01)
    running_started = SignalEvent()
    release_running = SignalEvent()
    queued_started = SignalEvent()
    worker.stopping.clear()

    def running_task():
        running_started.set()
        release_running.wait(2)

    pool = ThreadPoolExecutor(max_workers=1)
    running = pool.submit(running_task)
    assert running_started.wait(1)
    queued = pool.submit(queued_started.set)
    worker.stopping.set()
    try:
        assert worker._drain_futures(pool, [running, queued]) is False
        assert queued.cancelled()
        assert not queued_started.is_set()
    finally:
        release_running.set()
        pool.shutdown(wait=True, cancel_futures=True)
        worker.stopping.clear()


def test_claim_and_successful_delivery_are_recorded(database, monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    event_id = make_event(database)
    claimed = worker.claim_events()
    assert len(claimed) == 1
    assert claimed[0][0] == event_id

    captured_headers = []

    def handler(request):
        captured_headers.append(dict(request.headers))
        return httpx.Response(204)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        worker.deliver_event(*claimed[0], client=client)

    assert captured_headers == [
        {**captured_headers[0], "idempotency-key": str(event_id)}
    ]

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


def test_worker_build_delivery_client_fails_closed_on_invalid_tls(
    tmp_path, monkeypatch
):
    from app.settings import SettingsError

    missing = str(tmp_path / "missing-ca.pem")
    monkeypatch.setattr(worker, "DELIVERY_CA_BUNDLE_PATH", missing)
    monkeypatch.setattr(worker, "DELIVERY_CLIENT_CERT_PATH", None)
    monkeypatch.setattr(worker, "DELIVERY_CLIENT_KEY_PATH", None)
    monkeypatch.setattr(worker, "DELIVERY_CLIENT_KEY_PASSWORD", "never-leak-pass")
    monkeypatch.setattr(worker, "validate_worker_preflight", lambda: None)
    monkeypatch.setattr(worker, "start_worker_metrics_server", lambda: None)
    monkeypatch.setattr(worker, "start_worker_health_server", lambda: None)

    claim_called = False

    def fail_if_polled(**_kwargs):
        nonlocal claim_called
        claim_called = True
        return []

    monkeypatch.setattr(worker, "claim_events", fail_if_polled)
    worker.stopping.clear()

    with pytest.raises(SettingsError) as exc_info:
        worker.run_worker()
    assert "never-leak-pass" not in str(exc_info.value)
    assert claim_called is False


def test_worker_default_ssl_context_is_none(monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_CA_BUNDLE_PATH", None)
    monkeypatch.setattr(worker, "DELIVERY_CLIENT_CERT_PATH", None)
    monkeypatch.setattr(worker, "DELIVERY_CLIENT_KEY_PATH", None)
    monkeypatch.setattr(worker, "DELIVERY_CLIENT_KEY_PASSWORD", None)
    assert worker.build_ssl_context() is None
    with worker.build_delivery_client() as client:
        assert client._transport._pool._ssl_context.minimum_version is not None
        assert client._transport._pool._ssl_context.check_hostname is True


@pytest.mark.parametrize("configured", [False, True])
def test_worker_started_log_emits_tls_booleans_without_secrets(
    monkeypatch, caplog, configured
):
    secret_ca = "/secret/path/ca-bundle.pem"
    secret_cert = "/secret/path/client-cert.pem"
    secret_key = "/secret/path/client-key.pem"
    secret_pass = "ultra-secret-mtls-passphrase"

    monkeypatch.setattr(worker, "DELIVERY_CA_BUNDLE_PATH", secret_ca if configured else None)
    monkeypatch.setattr(
        worker, "DELIVERY_CLIENT_CERT_PATH", secret_cert if configured else None
    )
    monkeypatch.setattr(
        worker, "DELIVERY_CLIENT_KEY_PATH", secret_key if configured else None
    )
    monkeypatch.setattr(
        worker, "DELIVERY_CLIENT_KEY_PASSWORD", secret_pass if configured else None
    )

    class FakeClient:
        def __enter__(self):
            worker.stopping.set()
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(worker, "validate_worker_preflight", lambda: None)
    monkeypatch.setattr(worker, "start_worker_metrics_server", lambda: None)
    monkeypatch.setattr(worker, "start_worker_health_server", lambda: None)
    monkeypatch.setattr(worker, "build_delivery_client", FakeClient)
    monkeypatch.setattr(worker.telemetry, "instrument_client", lambda _c: None)
    worker.stopping.clear()

    try:
        with caplog.at_level(logging.INFO, logger="relaygrid.worker"):
            worker.run_worker()
    finally:
        worker.stopping.clear()

    record = next(
        rec for rec in caplog.records if rec.getMessage() == "worker_started"
    )
    payload = json.loads(worker.JsonFormatter().format(record))
    assert payload["custom_ca_enabled"] is configured
    assert payload["tls_client_cert_enabled"] is configured
    rendered = json.dumps(payload)
    for forbidden in (secret_ca, secret_cert, secret_key, secret_pass):
        assert forbidden not in rendered


def test_worker_records_tls_error_code_without_leaking_secrets(
    database, monkeypatch, caplog
):
    import ssl

    secret_pass = "never-log-this-passphrase"
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://hooks.example/webhook")
    monkeypatch.setattr(worker, "DELIVERY_CLIENT_KEY_PASSWORD", secret_pass)
    event_id = make_event(database)
    claimed = worker.claim_events()

    def raise_tls(request):
        try:
            raise ssl.SSLCertVerificationError("certificate verify failed")
        except ssl.SSLCertVerificationError as exc:
            raise httpx.ConnectError("TLS handshake failed", request=request) from exc

    transport = httpx.MockTransport(raise_tls)
    with caplog.at_level(logging.INFO, logger="relaygrid.worker"):
        with httpx.Client(transport=transport) as client:
            worker.deliver_event(*claimed[0], client=client)

    with database() as db:
        event = db.get(Event, event_id)
        attempt = db.scalar(
            select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id)
        )
        assert event.error_code == "tls_error"
        assert attempt.error_code == "tls_error"
        assert secret_pass not in (event.last_error or "")
        assert secret_pass not in (attempt.error or "")

    assert secret_pass not in caplog.text


def _forbid_dns(_host, _port):
    raise AssertionError("preflight must not invoke DNS resolution")


@pytest.mark.parametrize(
    ("url", "allow_http", "allowed_hosts"),
    [
        ("http://example.com/hook", False, ()),
        ("http://169.254.169.254/latest/meta-data/", True, ()),
        ("https://10.0.0.10/hook", False, ()),
        ("https://127.0.0.1:8001/hook", False, ()),
    ],
)
def test_preflight_blocks_disallowed_delivery_urls_before_claiming(
    sqlite, monkeypatch, url, allow_http, allowed_hosts
):
    event_id = make_event(sqlite, status="pending", attempts=0)
    monkeypatch.setattr(worker, "DELIVERY_URL", url)
    monkeypatch.setattr(worker, "ALLOW_INSECURE_HTTP_DESTINATIONS", allow_http)
    monkeypatch.setattr(worker, "DELIVERY_ALLOWED_HOSTS", allowed_hosts)
    monkeypatch.setattr(
        worker,
        "build_network_policy",
        lambda: worker.NetworkPolicy(
            allow_insecure_http=allow_http,
            allowed_hosts=allowed_hosts,
            resolver=_forbid_dns,
        ),
    )

    with pytest.raises(worker.SSRFBlockedError):
        worker.run_worker()

    with sqlite() as db:
        event = db.get(Event, event_id)
        assert event.status == "pending"
        assert event.attempts == 0


@pytest.mark.parametrize(
    ("url", "allow_http", "allowed_hosts"),
    [
        ("https://webhook.example.com/events", False, ()),
        ("http://127.0.0.1:8001/webhooks/test", True, ("127.0.0.1:8001",)),
    ],
)
def test_preflight_accepts_valid_and_allowlisted_urls_without_dns(
    sqlite, url, allow_http, allowed_hosts
):
    policy = worker.NetworkPolicy(
        allow_insecure_http=allow_http,
        allowed_hosts=allowed_hosts,
        resolver=_forbid_dns,
    )
    worker.validate_worker_preflight(policy=policy, delivery_url=url, check_schema=True)


def test_preflight_fails_fast_when_schema_is_missing(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    empty_engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    empty_factory = sessionmaker(bind=empty_engine)
    monkeypatch.setattr(worker, "SessionLocal", empty_factory)
    policy = worker.NetworkPolicy(resolver=_forbid_dns)

    try:
        with pytest.raises(RuntimeError, match="python -m app.db.migrate"):
            worker.validate_worker_preflight(
                policy=policy,
                delivery_url="https://webhook.example.com/hook",
                check_schema=True,
            )
    finally:
        empty_engine.dispose()


def test_worker_started_logs_sanitized_origin_only(monkeypatch, caplog):
    secret_url = "https://user:pass@hook.example/secret?tok=123#frag"
    monkeypatch.setattr(worker, "DELIVERY_URL", secret_url)
    monkeypatch.setattr(worker, "validate_worker_preflight", lambda: None)
    monkeypatch.setattr(worker, "start_worker_metrics_server", lambda: None)
    monkeypatch.setattr(worker, "start_worker_health_server", lambda: None)
    monkeypatch.setattr(worker, "claim_events", lambda **_kw: [])

    class DummyClient:
        def __enter__(self):
            worker.stopping.set()
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(worker, "build_delivery_client", DummyClient)
    monkeypatch.setattr(worker.telemetry, "instrument_client", lambda _c: None)
    worker.stopping.clear()

    try:
        with caplog.at_level(logging.INFO, logger="relaygrid.worker"):
            worker.run_worker()
    finally:
        worker.stopping.clear()

    started = [r for r in caplog.records if r.getMessage() == "worker_started"]
    assert len(started) == 1
    assert started[0].delivery_target_origin == "https://hook.example"
    assert not hasattr(started[0], "delivery_url")
    assert "user:pass" not in caplog.text
    assert "tok=123" not in caplog.text
    assert "/secret" not in caplog.text
