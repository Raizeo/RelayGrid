import http.client
import socket
import logging
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy.exc import SQLAlchemyError

from app.db.models import DeliveryAttempt, Event
from app.receiver import main as receiver
from app.worker import main as worker


def sample_value(name: str, labels: dict[str, str] | None = None) -> float:
    value = REGISTRY.get_sample_value(name, labels or {})
    return 0.0 if value is None else float(value)


def test_queue_metrics_refresh_tracks_due_states_and_expired_leases(database, monkeypatch):
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 30)
    now = datetime.now(timezone.utc)
    with database() as db:
        pending = Event(
            event_type="test.pending", payload={}, created_at=now - timedelta(seconds=20)
        )
        due_retry = Event(
            event_type="test.retry.due",
            payload={},
            status="retry_scheduled",
            created_at=now - timedelta(seconds=40),
            next_attempt_at=now - timedelta(seconds=1),
        )
        future_retry = Event(
            event_type="test.retry.future",
            payload={},
            status="retry_scheduled",
            created_at=now - timedelta(seconds=60),
            next_attempt_at=now + timedelta(seconds=60),
        )
        fresh_processing = Event(
            event_type="test.processing.fresh",
            payload={},
            status="processing",
            processing_started_at=now - timedelta(seconds=5),
        )
        expired_processing = Event(
            event_type="test.processing.expired",
            payload={},
            status="processing",
            processing_started_at=now - timedelta(seconds=60),
        )
        failed = Event(event_type="test.failed", payload={}, status="failed")
        db.add_all([pending, due_retry, future_retry, fresh_processing, expired_processing, failed])
        db.commit()

    assert worker.refresh_queue_metrics(force=True)
    assert sample_value("relaygrid_queue_events", {"status": "pending"}) == 1
    assert sample_value("relaygrid_queue_events", {"status": "retry_scheduled"}) == 2
    assert sample_value("relaygrid_queue_events", {"status": "processing"}) == 2
    assert sample_value("relaygrid_queue_events", {"status": "failed"}) == 1
    assert sample_value("relaygrid_queue_oldest_due_age_seconds", {"status": "pending"}) >= 19
    assert sample_value("relaygrid_queue_oldest_due_age_seconds", {"status": "retry_scheduled"}) >= 39
    assert sample_value("relaygrid_queue_oldest_due_age_seconds", {"status": "processing"}) == 0
    assert sample_value("relaygrid_queue_oldest_due_age_seconds", {"status": "failed"}) == 0
    assert sample_value("relaygrid_expired_leases_count") == 1


def test_queue_metrics_refresh_is_cached_for_configured_interval(database, monkeypatch):
    monkeypatch.setattr(worker, "QUEUE_METRICS_REFRESH_SECONDS", 60)
    monkeypatch.setattr(worker, "_queue_metrics_last_refresh", None)
    assert worker.refresh_queue_metrics()
    assert not worker.refresh_queue_metrics()


def test_queue_metrics_set_empty_states_to_zero(database, monkeypatch):
    monkeypatch.setattr(worker, "_queue_metrics_last_refresh", None)
    assert worker.refresh_queue_metrics(force=True)

    for status in ("pending", "retry_scheduled", "processing", "failed"):
        assert sample_value("relaygrid_queue_events", {"status": status}) == 0
        assert sample_value("relaygrid_queue_oldest_due_age_seconds", {"status": status}) == 0
    assert sample_value("relaygrid_expired_leases_count") == 0


def test_queue_metrics_database_error_preserves_values_and_worker_health(monkeypatch, caplog):
    before = sample_value("relaygrid_queue_events", {"status": "pending"})

    class BrokenSession:
        def __enter__(self):
            raise RuntimeError("database connection includes secret details")

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(worker, "SessionLocal", BrokenSession)
    with caplog.at_level(logging.WARNING, logger="relaygrid.worker"):
        assert worker.refresh_queue_metrics(force=True)

    assert sample_value("relaygrid_queue_events", {"status": "pending"}) == before
    assert "queue_metrics_refresh_failed" in caplog.text
    assert "database connection includes secret details" not in caplog.text
    assert getattr(caplog.records[-1], "error", None) == "RuntimeError"


@pytest.fixture
def client(database, monkeypatch):
    def get_test_db():
        with database() as db:
            yield db

    monkeypatch.delenv("RELAYGRID_API_KEY", raising=False)
    monkeypatch.setenv("RELAYGRID_AUTH_DISABLED", "true")
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    monkeypatch.setitem(receiver.app.dependency_overrides, receiver.get_db, get_test_db)
    with TestClient(receiver.app) as test_client:
        yield test_client


def test_metrics_endpoint_exposes_prometheus_text_and_respects_toggle(client, monkeypatch):
    monkeypatch.setenv("RELAYGRID_API_KEY", "metrics-test-api-key")
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "# HELP relaygrid_events_ingested_total" in response.text
    assert "# TYPE relaygrid_delivery_attempts_total counter" in response.text
    assert "# HELP relaygrid_worker_delivery_errors_total" in response.text
    assert "relaygrid_worker_poll_errors_total" not in response.text

    monkeypatch.setenv("METRICS_ENABLED", "false")
    disabled = client.get("/metrics")
    assert disabled.status_code == 404


def test_metrics_disabled_access_mode_returns_non_revealing_404(client, monkeypatch):
    monkeypatch.setenv("METRICS_ACCESS", "disabled")
    response = client.get("/metrics")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert response.json()["error"]["message"] == "Not Found"
    assert "relaygrid_" not in response.text
    assert client.get("/health").status_code == 200


def test_metrics_api_key_access_mode(client, monkeypatch):
    monkeypatch.setenv("METRICS_ACCESS", "api_key")

    # No key configured (auth-disabled fixture): fail closed, never open.
    monkeypatch.delenv("RELAYGRID_API_KEY", raising=False)
    unconfigured = client.get("/metrics")
    assert unconfigured.status_code == 404
    assert "relaygrid_" not in unconfigured.text

    monkeypatch.setenv("RELAYGRID_API_KEY", "metrics-access-secret")
    denied = client.get("/metrics")
    assert denied.status_code == 404
    assert denied.json()["error"]["code"] == "not_found"
    assert denied.json()["error"]["message"] == "Not Found"
    assert "relaygrid_" not in denied.text

    wrong = client.get("/metrics", headers={"X-API-Key": "wrong"})
    assert wrong.status_code == 404
    assert "relaygrid_" not in wrong.text

    allowed = client.get("/metrics", headers={"X-API-Key": "metrics-access-secret"})
    assert allowed.status_code == 200
    assert "# HELP relaygrid_events_ingested_total" in allowed.text
    assert client.get("/health").status_code == 200

    # Comparison parity with require_api_key: the configured value is compared
    # verbatim (strip() only decides blankness), so a padded configured key
    # does not suddenly match the unpadded scrape credential here only.
    monkeypatch.setenv("RELAYGRID_API_KEY", " metrics-access-secret ")
    padded = client.get("/metrics", headers={"X-API-Key": "metrics-access-secret"})
    assert padded.status_code == 404
    assert "relaygrid_" not in padded.text


def test_ingestion_and_replay_metrics_track_outcomes_without_high_cardinality(client, monkeypatch):
    before_accepted = sample_value("relaygrid_events_ingested_total", {"outcome": "accepted"})
    before_duplicate = sample_value("relaygrid_events_ingested_total", {"outcome": "duplicate"})
    before_rejected = sample_value("relaygrid_events_ingested_total", {"outcome": "rejected"})
    before_replayed = sample_value("relaygrid_events_replayed_total", {"outcome": "accepted"})
    before_req_duration = sample_value(
        "relaygrid_http_request_duration_seconds_count",
        {"method": "POST", "route": "/v1/events"},
    )

    accepted = client.post(
        "/v1/events",
        headers={"Idempotency-Key": "idem-secret-1", "X-Request-ID": "req-secret-1"},
        json={"event_type": "billing.invoice.paid", "payload": {"secret_token": "tok_sensitive_123"}},
    )
    assert accepted.status_code == 202
    event_id = accepted.json()["id"]

    duplicate = client.post(
        "/v1/events",
        headers={"Idempotency-Key": "idem-secret-1"},
        json={"event_type": "billing.invoice.paid", "payload": {"secret_token": "tok_sensitive_123"}},
    )
    assert duplicate.status_code == 200

    rejected_schema = client.post("/v1/events", json={"event_type": "bad.event", "payload": {}, "extra": 1})
    assert rejected_schema.status_code == 422

    monkeypatch.setenv("RELAYGRID_API_KEY", "super-secret-api-key")
    rejected_auth = client.post("/v1/events", json={"event_type": "unauth.event", "payload": {}})
    assert rejected_auth.status_code == 401
    monkeypatch.delenv("RELAYGRID_API_KEY", raising=False)

    replayed = client.post(f"/v1/events/{event_id}/replay")
    assert replayed.status_code == 202

    assert sample_value("relaygrid_events_ingested_total", {"outcome": "accepted"}) == before_accepted + 1
    assert sample_value("relaygrid_events_ingested_total", {"outcome": "duplicate"}) == before_duplicate + 1
    assert sample_value("relaygrid_events_ingested_total", {"outcome": "rejected"}) == before_rejected + 2
    assert sample_value("relaygrid_events_replayed_total", {"outcome": "accepted"}) == before_replayed + 1
    assert (
        sample_value(
            "relaygrid_http_request_duration_seconds_count",
            {"method": "POST", "route": "/v1/events"},
        )
        == before_req_duration + 4
    )

    metrics_text = client.get("/metrics").text
    assert 'route="/v1/events/{event_id}/replay"' in metrics_text
    for forbidden in (event_id, "billing.invoice.paid", "tok_sensitive_123", "idem-secret-1", "req-secret-1", "super-secret-api-key"):
        assert forbidden not in metrics_text


def test_worker_delivery_metrics_distinguish_outcomes_and_latency(database, monkeypatch):
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 3)

    with database() as db:
        ok_event = Event(event_type="test.ok", payload={"n": 1})
        retry_event = Event(event_type="test.retry", payload={"n": 2})
        fail_event = Event(event_type="test.fail", payload={"n": 3})
        db.add_all([ok_event, retry_event, fail_event])
        db.commit()
        ids = (ok_event.id, retry_event.id, fail_event.id)

    before_claimed = sample_value("relaygrid_worker_events_claimed_total", {"claim_type": "fresh"})
    before_delivered = sample_value("relaygrid_delivery_attempts_total", {"outcome": "delivered"})
    before_retry = sample_value("relaygrid_delivery_attempts_total", {"outcome": "retry_scheduled"})
    before_failed = sample_value("relaygrid_delivery_attempts_total", {"outcome": "failed"})
    before_delivered_dur = sample_value("relaygrid_delivery_duration_seconds_count", {"outcome": "delivered"})
    before_terminal_first = sample_value(
        "relaygrid_delivery_events_total", {"outcome": "delivered", "attempt": "first"}
    )
    before_terminal_failed = sample_value(
        "relaygrid_delivery_events_total", {"outcome": "failed", "attempt": "first"}
    )

    claimed = worker.claim_events(batch_size=10)
    assert len(claimed) == 3
    assert sample_value("relaygrid_worker_events_claimed_total", {"claim_type": "fresh"}) == before_claimed + 3

    by_event = dict(claimed)
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(204))) as client:
        worker.deliver_event(ids[0], by_event[ids[0]], client=client)
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(503))) as client:
        worker.deliver_event(ids[1], by_event[ids[1]], client=client)
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(400))) as client:
        worker.deliver_event(ids[2], by_event[ids[2]], client=client)

    assert sample_value("relaygrid_delivery_attempts_total", {"outcome": "delivered"}) == before_delivered + 1
    assert sample_value("relaygrid_delivery_attempts_total", {"outcome": "retry_scheduled"}) == before_retry + 1
    assert sample_value("relaygrid_delivery_attempts_total", {"outcome": "failed"}) == before_failed + 1
    assert sample_value("relaygrid_delivery_duration_seconds_count", {"outcome": "delivered"}) == before_delivered_dur + 1
    assert sample_value(
        "relaygrid_delivery_events_total", {"outcome": "delivered", "attempt": "first"}
    ) == before_terminal_first + 1
    assert sample_value(
        "relaygrid_delivery_events_total", {"outcome": "failed", "attempt": "first"}
    ) == before_terminal_failed + 1


def test_terminal_slo_metrics_count_eventual_success_and_acceptance_latency(database, monkeypatch):
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 3)
    monkeypatch.setattr(worker, "retry_delay", lambda _attempt: 0)

    with database() as db:
        event = Event(
            event_type="test.delayed-success",
            payload={},
            created_at=datetime.now(timezone.utc) - timedelta(seconds=60),
        )
        db.add(event)
        db.commit()
        event_id = event.id

    before_retry = sample_value("relaygrid_delivery_attempts_total", {"outcome": "retry_scheduled"})
    before_eventual = sample_value(
        "relaygrid_delivery_events_total", {"outcome": "delivered", "attempt": "retried"}
    )
    before_duration = sample_value(
        "relaygrid_delivery_event_duration_seconds_sum", {"outcome": "delivered"}
    )

    first_claim = worker.claim_events()
    with httpx.Client(transport=httpx.MockTransport(lambda _req: httpx.Response(503))) as client:
        worker.deliver_event(event_id, dict(first_claim)[event_id], client=client)
    second_claim = worker.claim_events()
    with httpx.Client(transport=httpx.MockTransport(lambda _req: httpx.Response(204))) as client:
        worker.deliver_event(event_id, dict(second_claim)[event_id], client=client)

    assert sample_value("relaygrid_delivery_attempts_total", {"outcome": "retry_scheduled"}) == before_retry + 1
    assert sample_value(
        "relaygrid_delivery_events_total", {"outcome": "delivered", "attempt": "retried"}
    ) == before_eventual + 1
    assert sample_value("relaygrid_delivery_event_duration_seconds_sum", {"outcome": "delivered"}) >= before_duration + 60


def test_worker_lease_reclaim_records_interrupted_and_reclaimed_metrics(database, monkeypatch):
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 5)
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 3)

    with database() as db:
        stale = Event(
            event_type="test.stale",
            payload={},
            status="processing",
            attempts=1,
            processing_started_at=datetime.now(timezone.utc) - timedelta(seconds=10),
        )
        db.add(stale)
        db.flush()
        db.add(DeliveryAttempt(event_id=stale.id, attempt_number=1, status="processing"))
        db.commit()

    before_interrupted = sample_value("relaygrid_delivery_attempts_total", {"outcome": "interrupted"})
    before_reclaimed = sample_value("relaygrid_worker_events_claimed_total", {"claim_type": "reclaimed"})

    claimed = worker.claim_events()
    assert len(claimed) == 1
    assert sample_value("relaygrid_delivery_attempts_total", {"outcome": "interrupted"}) == before_interrupted + 1
    assert sample_value("relaygrid_worker_events_claimed_total", {"claim_type": "reclaimed"}) == before_reclaimed + 1


def test_exhaustion_on_reclaim_uses_exhausted_metric_not_delivery_failed(database, monkeypatch):
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 5)
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 1)

    with database() as db:
        stale = Event(
            event_type="test.exhausted",
            payload={},
            status="processing",
            attempts=1,
            processing_started_at=datetime.now(timezone.utc) - timedelta(seconds=10),
        )
        db.add(stale)
        db.flush()
        db.add(DeliveryAttempt(event_id=stale.id, attempt_number=1, status="processing"))
        db.commit()

    before_failed = sample_value("relaygrid_delivery_attempts_total", {"outcome": "failed"})
    before_exhausted = sample_value("relaygrid_events_exhausted_total")
    before_interrupted = sample_value("relaygrid_delivery_attempts_total", {"outcome": "interrupted"})

    assert worker.claim_events() == []
    assert sample_value("relaygrid_delivery_attempts_total", {"outcome": "failed"}) == before_failed
    assert sample_value("relaygrid_events_exhausted_total") == before_exhausted + 1
    assert sample_value("relaygrid_delivery_attempts_total", {"outcome": "interrupted"}) == before_interrupted + 1


def test_claim_commit_failure_does_not_increment_metrics(database, monkeypatch):
    from sqlalchemy import event

    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    with database() as db:
        db.add(Event(event_type="test.rollback", payload={}))
        db.commit()

    before_fresh = sample_value("relaygrid_worker_events_claimed_total", {"claim_type": "fresh"})

    def fail_commit(_session):
        raise RuntimeError("simulated commit failure")

    event.listen(database, "before_commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match="simulated commit failure"):
            worker.claim_events()
    finally:
        event.remove(database, "before_commit", fail_commit)

    assert sample_value("relaygrid_worker_events_claimed_total", {"claim_type": "fresh"}) == before_fresh


def test_worker_delivery_task_exception_increments_delivery_errors(monkeypatch):
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    monkeypatch.setattr(worker, "start_worker_metrics_server", lambda: None)
    monkeypatch.setattr(worker, "start_worker_health_server", lambda: None)
    monkeypatch.setattr(worker.telemetry, "instrument_client", lambda client: None)
    monkeypatch.setattr(worker, "claim_events", lambda **kwargs: [("event", "attempt")])
    before = sample_value("relaygrid_worker_delivery_errors_total")
    worker.stopping.clear()

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fail_delivery(*_args):
        worker.stopping.set()
        raise RuntimeError("delivery task failed")

    monkeypatch.setattr(worker, "build_delivery_client", FakeClient)
    monkeypatch.setattr(worker, "deliver_event", fail_delivery)
    try:
        worker.run_worker()
    finally:
        worker.stopping.clear()

    assert sample_value("relaygrid_worker_delivery_errors_total") == before + 1


def test_worker_metrics_server_serves_and_stops_cleanly(monkeypatch):
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    assert worker.start_worker_metrics_server(port=0) is None

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        free_port = sock.getsockname()[1]

    server = worker.start_worker_metrics_server(port=free_port, addr="127.0.0.1")
    assert server is not None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", free_port, timeout=2)
        conn.request("GET", "/metrics")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        conn.close()
        assert resp.status == 200
        assert "relaygrid_delivery_attempts_total" in body
    finally:
        server.shutdown()
        server.server_close()


def test_ingestion_outcomes_exist_at_startup():
    """In a process of its own, because other tests in this one already count events."""
    script = "from app.metrics import render_metrics; print(render_metrics()[0].decode())"
    output = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    ).stdout

    for outcome in ("accepted", "duplicate", "conflict", "rejected", "error"):
        assert f'relaygrid_events_ingested_total{{outcome="{outcome}"}} 0.0' in output


def test_replay_metrics_count_duplicates_and_conflicts(client):
    def counts():
        return [
            sample_value("relaygrid_events_replayed_total", {"outcome": outcome})
            for outcome in ("accepted", "duplicate", "conflict", "rejected")
        ]

    first, second = (
        client.post("/v1/events", json={"event_type": "test", "payload": {}}).json()["id"]
        for _ in range(2)
    )
    before = counts()
    for event_id, key in ((first, "k"), (first, "k"), (second, "k"), (first, "bad key")):
        client.post(f"/v1/events/{event_id}/replay", headers={"Idempotency-Key": key})

    assert [after - start for after, start in zip(counts(), before)] == [1, 1, 1, 1]


def test_worker_health_probes_cover_heartbeat_database_and_shutdown(monkeypatch):
    monkeypatch.setenv("METRICS_ENABLED", "false")
    monkeypatch.setattr(worker, "WORKER_HEALTH_MAX_STALL_SECONDS", 1.0)
    assert worker.start_worker_health_server(port=0) is None
    worker.stopping.clear()

    class FakeDatabase:
        unavailable = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _query):
            if self.unavailable:
                raise SQLAlchemyError("database unavailable")

    database = FakeDatabase()
    monkeypatch.setattr(worker, "SessionLocal", lambda: database)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        free_port = sock.getsockname()[1]

    worker.mark_worker_heartbeat()
    server = worker.start_worker_health_server(port=free_port, addr="127.0.0.1")
    assert server is not None

    def get_status(path):
        conn = http.client.HTTPConnection("127.0.0.1", free_port, timeout=2)
        conn.request("GET", path)
        response = conn.getresponse()
        response.read()
        conn.close()
        return response.status

    try:
        assert get_status("/health") == 200
        assert get_status("/ready") == 200
        monkeypatch.setattr(worker, "_worker_heartbeat_at", time.monotonic() - 2)
        assert get_status("/health") == 503
        assert get_status("/ready") == 503
        worker.mark_worker_heartbeat()
        database.unavailable = True
        assert get_status("/ready") == 503
        database.unavailable = False
        assert get_status("/ready") == 200
        worker.stopping.set()
        assert get_status("/health") == 503
        assert get_status("/ready") == 503
    finally:
        worker.stopping.clear()
        server.shutdown()
        server.server_close()