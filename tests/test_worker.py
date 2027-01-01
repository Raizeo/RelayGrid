from datetime import datetime, timedelta, timezone
import logging
from random import Random

import httpx
import pytest
from sqlalchemy import func, select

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
    retry_scheduled = make_event(database, status="retry_scheduled", created_at=old)
    processing = make_event(database, status="processing", created_at=old)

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
        assert event.attempts == 2
        assert event.status == "processing"


def test_exhausted_event_after_worker_crash_becomes_failed(database, monkeypatch):
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 5)
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 1)
    event_id = make_event(
        database,
        status="processing",
        attempts=1,
        next_attempt_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        processing_started_at=datetime.now(timezone.utc) - timedelta(seconds=10),
    )
    claimed = worker.claim_events()
    assert claimed == []
    with database() as db:
        event = db.get(Event, event_id)
        assert event.status == "failed"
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


def _operational_error(message: str = "connection lost"):
    from sqlalchemy.exc import OperationalError

    return OperationalError("SELECT 1", {}, Exception(message))


def _prepare_worker_loop(monkeypatch):
    monkeypatch.setattr(worker, "start_worker_metrics_server", lambda: None)
    monkeypatch.setattr(worker, "EVENT_RETENTION_DAYS", 0)
    monkeypatch.setattr(worker, "metrics_enabled", lambda: False)
    monkeypatch.setattr(worker.telemetry, "instrument_client", lambda _client: None)

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(worker.httpx, "Client", FakeClient)
    worker.stopping.clear()


def test_db_retry_delay_exponential_progression_bounds_and_jitter(monkeypatch):
    monkeypatch.setattr(worker, "DB_RETRY_BACKOFF_BASE", 2.0)
    monkeypatch.setattr(worker, "DB_RETRY_BACKOFF_MAX", 6.0)

    # Deterministic bounds check with min/max RNG stubs.
    class MinRng:
        @staticmethod
        def uniform(low, _high):
            return low

    class MaxRng:
        @staticmethod
        def uniform(_low, high):
            return high

    assert [worker.db_retry_delay(n, rng=MaxRng()) for n in (0, 1, 2, 3, 4)] == [2.0, 2.0, 4.0, 6.0, 6.0]
    assert [worker.db_retry_delay(n, rng=MinRng()) for n in (0, 1, 2, 3, 4)] == [1.0, 1.0, 2.0, 3.0, 3.0]

    rng = Random(42)
    for failure_count, expected_upper in ((1, 2.0), (2, 4.0), (3, 6.0), (10, 6.0)):
        for _ in range(50):
            delay = worker.db_retry_delay(failure_count, rng=rng)
            assert expected_upper * 0.5 <= delay <= expected_upper


@pytest.mark.parametrize(
    ("exc_factory", "expected"),
    [
        (lambda: _operational_error("timeout"), True),
        (lambda: __import__("sqlalchemy.exc", fromlist=["InterfaceError"]).InterfaceError("SELECT 1", {}, Exception("closed")), True),
        (lambda: __import__("sqlalchemy.exc", fromlist=["TimeoutError"]).TimeoutError("pool timeout"), True),
        (lambda: __import__("sqlalchemy.exc", fromlist=["DisconnectionError"]).DisconnectionError("dropped"), True),
        (
            lambda: __import__("sqlalchemy.exc", fromlist=["DBAPIError"]).DBAPIError(
                "SELECT 1", {}, Exception("gone"), connection_invalidated=True
            ),
            True,
        ),
        (
            lambda: __import__("sqlalchemy.exc", fromlist=["DBAPIError"]).DBAPIError(
                "SELECT 1", {}, Exception("other"), connection_invalidated=False
            ),
            False,
        ),
        (lambda: __import__("sqlalchemy.exc", fromlist=["ProgrammingError"]).ProgrammingError("SELECT 1", {}, Exception("syntax")), False),
        (lambda: __import__("sqlalchemy.exc", fromlist=["IntegrityError"]).IntegrityError("INSERT", {}, Exception("unique")), False),
        (lambda: __import__("sqlalchemy.exc", fromlist=["DataError"]).DataError("INSERT", {}, Exception("bad type")), False),
        (lambda: __import__("sqlalchemy.exc", fromlist=["InvalidRequestError"]).InvalidRequestError("bad state"), False),
        (lambda: ValueError("bug"), False),
        (lambda: RuntimeError("unexpected"), False),
    ],
)
def test_is_retryable_db_error_classification(exc_factory, expected):
    assert worker.is_retryable_db_error(exc_factory()) is expected


def test_run_worker_retries_transient_db_errors_and_resets_counter_on_empty_claim(monkeypatch, caplog):
    import json

    _prepare_worker_loop(monkeypatch)
    monkeypatch.setattr(worker, "DB_MAX_CONSECUTIVE_FAILURES", 3)
    monkeypatch.setattr(worker, "DB_RETRY_BACKOFF_BASE", 1.0)
    monkeypatch.setattr(worker, "DB_RETRY_BACKOFF_MAX", 10.0)
    monkeypatch.setattr(worker, "db_retry_delay", lambda n, **_kw: float(n))
    monkeypatch.setattr(worker, "POLL_INTERVAL", 0.01)

    secret = "postgresql://user:supersecret@db.internal:5432/relaygrid"
    outcomes = iter(
        [
            _operational_error(secret),
            _operational_error(secret),
            [],  # empty successful claim resets failure counter
            _operational_error(secret),
            "stop",
        ]
    )
    waits: list[float] = []

    def fake_claim(**_kwargs):
        item = next(outcomes)
        if item == "stop":
            worker.stopping.set()
            return []
        if isinstance(item, Exception):
            raise item
        return item

    def fake_wait(timeout):
        waits.append(timeout)
        return worker.stopping.is_set()

    monkeypatch.setattr(worker, "claim_events", fake_claim)
    monkeypatch.setattr(worker.stopping, "wait", fake_wait)

    try:
        with caplog.at_level(logging.WARNING, logger="relaygrid.worker"):
            worker.run_worker()
    finally:
        worker.stopping.clear()

    # After 2 failures (delays 1.0, 2.0), the empty claim resets the counter (poll wait 0.01),
    # then the next failure restarts at delay 1.0 before the final "stop" empty claim (poll wait 0.01).
    assert waits == [1.0, 2.0, 0.01, 1.0, 0.01]
    retry_records = [r for r in caplog.records if r.getMessage() == "worker_db_retry_scheduled"]
    assert [r.consecutive_failures for r in retry_records] == [1, 2, 1]
    formatter = worker.JsonFormatter()
    formatted = [json.loads(formatter.format(r)) for r in retry_records]
    assert formatted[0]["error"] == "OperationalError"
    assert formatted[0]["consecutive_failures"] == 1
    assert formatted[0]["max_consecutive_failures"] == 3
    assert formatted[0]["backoff_seconds"] == 1.0
    assert "supersecret" not in caplog.text
    assert all("supersecret" not in json.dumps(entry) for entry in formatted)


def test_run_worker_stops_after_bounded_consecutive_db_failures(monkeypatch, caplog):
    _prepare_worker_loop(monkeypatch)
    monkeypatch.setattr(worker, "DB_MAX_CONSECUTIVE_FAILURES", 3)
    monkeypatch.setattr(worker, "db_retry_delay", lambda n, **_kw: float(n))
    secret = "secret-db-password-value"
    calls = 0
    waits: list[float] = []

    def always_fail(**_kwargs):
        nonlocal calls
        calls += 1
        raise _operational_error(secret)

    monkeypatch.setattr(worker, "claim_events", always_fail)
    monkeypatch.setattr(worker.stopping, "wait", lambda timeout: (waits.append(timeout), False)[1])

    try:
        with caplog.at_level(logging.WARNING, logger="relaygrid.worker"):
            with pytest.raises(worker.DatabaseRetryError) as exc_info:
                worker.run_worker()
    finally:
        worker.stopping.clear()

    assert calls == 3
    assert waits == [1.0, 2.0]
    assert exc_info.value.consecutive_failures == 3
    assert exc_info.value.error_type == "OperationalError"
    assert secret not in str(exc_info.value)
    assert secret not in caplog.text
    assert "worker_db_failure_limit_exhausted" in caplog.text


def test_run_worker_does_not_retry_non_retryable_db_error(monkeypatch):
    from sqlalchemy.exc import ProgrammingError

    _prepare_worker_loop(monkeypatch)
    monkeypatch.setattr(worker, "DB_MAX_CONSECUTIVE_FAILURES", 5)
    calls = 0
    waits: list[float] = []

    def fail_programming(**_kwargs):
        nonlocal calls
        calls += 1
        raise ProgrammingError("SELECT missing", {}, Exception("relation does not exist"))

    monkeypatch.setattr(worker, "claim_events", fail_programming)
    monkeypatch.setattr(worker.stopping, "wait", lambda timeout: (waits.append(timeout), False)[1])

    try:
        with pytest.raises(ProgrammingError):
            worker.run_worker()
    finally:
        worker.stopping.clear()

    assert calls == 1
    assert waits == []


def test_shutdown_interrupts_db_retry_backoff_immediately(monkeypatch):
    _prepare_worker_loop(monkeypatch)
    monkeypatch.setattr(worker, "DB_MAX_CONSECUTIVE_FAILURES", 5)
    monkeypatch.setattr(worker, "db_retry_delay", lambda _n, **_kw: 60.0)
    calls = 0

    def fail_once(**_kwargs):
        nonlocal calls
        calls += 1
        raise _operational_error("db temporarily down")

    def wait_and_stop(timeout):
        assert timeout == 60.0
        worker.stopping.set()
        return True

    monkeypatch.setattr(worker, "claim_events", fail_once)
    monkeypatch.setattr(worker.stopping, "wait", wait_and_stop)

    try:
        worker.run_worker()
    finally:
        worker.stopping.clear()

    assert calls == 1


def test_db_retry_failures_do_not_increment_event_attempts_or_create_delivery_attempts(database, monkeypatch):
    event_id = make_event(database)
    _prepare_worker_loop(monkeypatch)
    monkeypatch.setattr(worker, "DB_MAX_CONSECUTIVE_FAILURES", 3)
    monkeypatch.setattr(worker, "db_retry_delay", lambda _n, **_kw: 0.01)

    original_backoff_base = worker.BACKOFF_BASE
    original_backoff_max = worker.BACKOFF_MAX
    monkeypatch.setattr(worker, "DB_RETRY_BACKOFF_BASE", 10.0)
    monkeypatch.setattr(worker, "DB_RETRY_BACKOFF_MAX", 20.0)
    assert worker.retry_delay(1, Random(7)) <= original_backoff_max
    assert worker.BACKOFF_BASE == original_backoff_base

    attempts = 0

    def fail_twice_then_stop(**_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise _operational_error("transient disconnect")
        worker.stopping.set()
        return []

    monkeypatch.setattr(worker, "claim_events", fail_twice_then_stop)
    monkeypatch.setattr(worker.stopping, "wait", lambda _timeout: False)

    try:
        worker.run_worker()
    finally:
        worker.stopping.clear()

    with database() as db:
        event = db.get(Event, event_id)
        attempt_count = db.scalar(
            select(func.count()).select_from(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id)
        )
        assert event.status == "pending"
        assert event.attempts == 0
        assert attempt_count == 0


def test_delivery_persistence_db_error_backs_off_without_duplicate_http_or_secret_leak(monkeypatch, caplog):
    _prepare_worker_loop(monkeypatch)
    monkeypatch.setattr(worker, "DB_MAX_CONSECUTIVE_FAILURES", 2)
    monkeypatch.setattr(worker, "db_retry_delay", lambda n, **_kw: float(n))
    secret = "delivery-commit-secret-password"
    deliver_calls = 0
    claim_calls = 0
    waits: list[float] = []

    def fake_claim(**_kwargs):
        nonlocal claim_calls
        claim_calls += 1
        return [(f"event-{claim_calls}", f"attempt-{claim_calls}")]

    def fake_deliver(_event_id, _attempt_id, _client):
        nonlocal deliver_calls
        deliver_calls += 1
        raise _operational_error(secret)

    monkeypatch.setattr(worker, "claim_events", fake_claim)
    monkeypatch.setattr(worker, "deliver_event", fake_deliver)
    monkeypatch.setattr(worker.stopping, "wait", lambda timeout: (waits.append(timeout), False)[1])

    try:
        with caplog.at_level(logging.WARNING, logger="relaygrid.worker"):
            with pytest.raises(worker.DatabaseRetryError) as exc_info:
                worker.run_worker()
    finally:
        worker.stopping.clear()

    # Each claimed batch invokes deliver_event exactly once (no HTTP retry on DB error).
    assert claim_calls == 2
    assert deliver_calls == 2
    assert waits == [1.0]
    assert exc_info.value.consecutive_failures == 2
    assert exc_info.value.error_type == "OperationalError"
    assert secret not in str(exc_info.value)
    assert secret not in caplog.text
    assert "delivery_db_error" in caplog.text
    assert "worker_db_failure_limit_exhausted" in caplog.text


def test_maintenance_tasks_are_skipped_while_db_is_backing_off(monkeypatch):
    _prepare_worker_loop(monkeypatch)
    monkeypatch.setattr(worker, "DB_MAX_CONSECUTIVE_FAILURES", 3)
    monkeypatch.setattr(worker, "EVENT_RETENTION_DAYS", 30)
    monkeypatch.setattr(worker, "metrics_enabled", lambda: True)
    monkeypatch.setattr(worker, "db_retry_delay", lambda _n, **_kw: 0.01)

    cleanup_calls = 0
    metrics_calls = 0
    claim_calls = 0

    def fake_cleanup():
        nonlocal cleanup_calls
        cleanup_calls += 1
        return 0

    def fake_metrics():
        nonlocal metrics_calls
        metrics_calls += 1
        return True

    def fake_claim(**_kwargs):
        nonlocal claim_calls
        claim_calls += 1
        if claim_calls <= 2:
            raise _operational_error("db down")
        worker.stopping.set()
        return []

    monkeypatch.setattr(worker, "cleanup_terminal_events", fake_cleanup)
    monkeypatch.setattr(worker, "refresh_queue_metrics", fake_metrics)
    monkeypatch.setattr(worker, "claim_events", fake_claim)
    monkeypatch.setattr(worker.stopping, "wait", lambda _timeout: False)

    try:
        worker.run_worker()
    finally:
        worker.stopping.clear()

    # Only called once before the first failure; skipped during consecutive retries.
    assert claim_calls == 3
    assert cleanup_calls == 1
    assert metrics_calls == 1


def test_non_retryable_db_error_in_delivery_future_drains_batch_and_fails_sanitized(monkeypatch, caplog):
    from sqlalchemy.exc import ProgrammingError

    _prepare_worker_loop(monkeypatch)
    monkeypatch.setattr(worker, "DB_MAX_CONSECUTIVE_FAILURES", 5)
    secret = "SELECT secret_col WHERE token='super-secret-sql-param'"
    waits: list[float] = []
    drained: list[str] = []

    def fake_claim(**_kwargs):
        return [("event-1", "attempt-1"), ("event-2", "attempt-2")]

    def fake_deliver(event_id, _attempt_id, _client):
        drained.append(event_id)
        if event_id == "event-1":
            raise ProgrammingError("UPDATE events SET status='delivered'", {"token": "super-secret-sql-param"}, Exception(secret))

    monkeypatch.setattr(worker, "claim_events", fake_claim)
    monkeypatch.setattr(worker, "deliver_event", fake_deliver)
    monkeypatch.setattr(worker.stopping, "wait", lambda timeout: (waits.append(timeout), False)[1])

    try:
        with caplog.at_level(logging.WARNING, logger="relaygrid.worker"):
            with pytest.raises(worker.DatabaseFatalError) as exc_info:
                worker.run_worker()
    finally:
        worker.stopping.clear()

    # Both futures in the batch completed before the worker raised DatabaseFatalError.
    assert sorted(drained) == ["event-1", "event-2"]
    assert waits == []
    assert exc_info.value.error_type == "ProgrammingError"
    assert exc_info.value.__cause__ is None
    assert "super-secret-sql-param" not in str(exc_info.value)
    assert "UPDATE events" not in str(exc_info.value)
    assert "super-secret-sql-param" not in caplog.text
    assert "UPDATE events" not in caplog.text
    fatal_records = [r for r in caplog.records if r.getMessage() == "delivery_fatal_db_error"]
    assert len(fatal_records) == 1
    assert fatal_records[0].exc_info is None
    assert fatal_records[0].error == "ProgrammingError"


def test_non_db_delivery_exception_keeps_existing_behavior(monkeypatch, caplog):
    _prepare_worker_loop(monkeypatch)
    monkeypatch.setattr(worker, "DB_MAX_CONSECUTIVE_FAILURES", 1)
    calls = 0
    waits: list[float] = []

    def fake_claim(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return [("event-1", "attempt-1")]
        worker.stopping.set()
        return []

    def fake_deliver(_event_id, _attempt_id, _client):
        raise RuntimeError("ordinary app failure")

    monkeypatch.setattr(worker, "claim_events", fake_claim)
    monkeypatch.setattr(worker, "deliver_event", fake_deliver)
    monkeypatch.setattr(worker.stopping, "wait", lambda timeout: (waits.append(timeout), False)[1])

    try:
        with caplog.at_level(logging.ERROR, logger="relaygrid.worker"):
            worker.run_worker()
    finally:
        worker.stopping.clear()

    # Ordinary non-DB exception is logged and does not stop the worker loop or trigger DB backoff.
    assert calls == 2
    assert waits == [worker.POLL_INTERVAL]
    error_records = [r for r in caplog.records if r.getMessage() == "delivery_worker_error"]
    assert len(error_records) == 1
    assert error_records[0].exc_info is not None
