"""Latency histograms and log correlation."""
import io
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from prometheus_client import REGISTRY

from app.db.models import Event
from app.receiver import main as receiver
from app.worker import main as worker
from tests.test_tracing import no_provider, spans  # noqa: F401  (fixtures)

LATENCY = "relaygrid_event_end_to_end_latency_seconds_count"
LAG = "relaygrid_delivery_queue_lag_seconds"


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def add_event(factory, **values):
    with factory() as db:
        event = Event(event_type="test.event", payload={"secret": "s3cret"}, **values)
        db.add(event)
        db.commit()
        return event.id


def deliver(status):
    transport = httpx.MockTransport(lambda request: httpx.Response(status))
    with httpx.Client(transport=transport) as client:
        for claim in worker.claim_events():
            worker.deliver_event(*claim, client=client)


def capture(monkeypatch, module):
    """Format at emit time, while the span is still active."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(module.JsonFormatter())
    monkeypatch.setattr(module.logger, "handlers", [handler])
    monkeypatch.setattr(module.logger, "level", logging.INFO)
    monkeypatch.setattr(module.logger, "disabled", False)
    module.logger.manager._clear_cache()
    return lambda: [json.loads(line) for line in stream.getvalue().splitlines()]


@pytest.mark.parametrize("status,expected", [(204, 1), (503, 0), (400, 0)])
def test_latency_only_on_delivered(database, status, expected):
    add_event(database)
    before = sample(LATENCY)
    deliver(status)
    assert sample(LATENCY) - before == expected


def test_no_latency_when_commit_fails(database, monkeypatch):
    add_event(database)
    (claim,) = worker.claim_events()
    before = sample(LATENCY)

    def fail(*_args, **_kwargs):
        raise RuntimeError("commit failed")

    monkeypatch.setattr("sqlalchemy.orm.session.SessionTransaction.commit", fail)
    transport = httpx.MockTransport(lambda request: httpx.Response(204))
    with httpx.Client(transport=transport) as client, pytest.raises(RuntimeError):
        worker.deliver_event(*claim, client=client)
    assert sample(LATENCY) == before


@pytest.mark.parametrize(
    "claim_type,values,low,high",
    [
        ("fresh", {"created_at": -20}, 20, 20),
        ("retry", {"status": "retry_scheduled", "created_at": -100, "next_attempt_at": -10}, 10, 10),
        ("reclaimed", {"status": "processing", "created_at": -100, "processing_started_at": -40}, 10, 10),
        ("fresh", {"created_at": 30}, 0, 0),  # clock skew is clamped
    ],
)
def test_queue_lag(database, monkeypatch, claim_type, values, low, high):
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 30)
    now = datetime.now(timezone.utc)
    add_event(database, **{k: now + timedelta(seconds=v) if isinstance(v, int) else v for k, v in values.items()})
    count = sample(LAG + "_count", claim_type=claim_type)
    total = sample(LAG + "_sum", claim_type=claim_type)
    assert len(worker.claim_events(now=now)) == 1
    assert sample(LAG + "_count", claim_type=claim_type) - count == 1
    assert low - 0.01 <= sample(LAG + "_sum", claim_type=claim_type) - total <= high + 0.01


def test_worker_log_without_tracing(database, monkeypatch):
    lines = capture(monkeypatch, worker)
    add_event(database, request_id="req-1")
    deliver(204)
    (line,) = [x for x in lines() if x["message"] == "delivery_finished"]
    assert line["request_id"] == "req-1"
    assert "trace_id" not in line and "span_id" not in line
    assert "s3cret" not in json.dumps(line)
    assert "delivery_url" not in line


def test_api_and_worker_logs_share_a_trace(client, spans, monkeypatch):  # noqa: F811
    api, work = capture(monkeypatch, receiver), capture(monkeypatch, worker)
    response = client.post(
        "/v1/events", json={"event_type": "a.b", "payload": {}}, headers={"X-Request-ID": "req-2"}
    )
    assert response.status_code == 202
    deliver(204)
    (accepted,) = [x for x in api() if x["message"] == "event_accepted"]
    (finished,) = [x for x in work() if x["message"] == "delivery_finished"]
    assert accepted["trace_id"] == finished["trace_id"]
    assert accepted["request_id"] == finished["request_id"] == "req-2"
    (span,) = [s for s in spans.exported() if s.name == "relaygrid.deliver"]
    assert finished["span_id"] == format(span.context.span_id, "016x")
