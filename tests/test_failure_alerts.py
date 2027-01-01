from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from queue import Queue
import threading
import time
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event as sqlalchemy_event

from app.db.models import Event
from app.delivery.errors import DeliveryErrorCode
from app.delivery.network_policy import NetworkPolicy
from app.metrics import FAILURE_ALERTS_TOTAL
from app.settings import SettingsError, load_settings
from app.worker import failure_alerts, main as worker


def alert() -> failure_alerts.FailureAlert:
    return failure_alerts.FailureAlert(
        uuid4(), "test.failure", 1, DeliveryErrorCode.HTTP_4XX_CLIENT,
        datetime.now(timezone.utc),
    )


def count(outcome):
    return FAILURE_ALERTS_TOTAL.labels(outcome=outcome)._value.get()


def wait_for_count(outcome, expected):
    deadline = time.monotonic() + 2
    while count(outcome) < expected and time.monotonic() < deadline:
        time.sleep(0.01)
    assert count(outcome) == expected


def test_alert_settings_are_opt_in_and_keep_url_out_of_repr():
    env = {"DATABASE_URL": "sqlite://"}
    settings = load_settings(env).worker
    assert settings.failure_alert_webhook_url is None
    assert settings.failure_alert_cooldown_seconds == 60
    env["FAILURE_ALERT_WEBHOOK_URL"] = "https://alerts.example/hook?token=private"
    assert load_settings(env).worker.failure_alert_webhook_url == env["FAILURE_ALERT_WEBHOOK_URL"]
    assert "token=private" not in repr(load_settings(env).worker)
    env["FAILURE_ALERT_COOLDOWN_SECONDS"] = "nan"
    with pytest.raises(SettingsError, match="FAILURE_ALERT_COOLDOWN_SECONDS"):
        load_settings(env)


def test_burst_is_coalesced_and_summary_sent_without_more_failures(monkeypatch):
    requests = Queue()
    first_sent = threading.Event()
    release = threading.Event()
    initial = alert()
    monkeypatch.setattr(failure_alerts, "ALERT_TIMEOUT_SECONDS", 5.0)

    def send(_self, item, suppressed):
        requests.put((item, suppressed))
        if suppressed == 0:
            first_sent.set()
            assert release.wait(3)
        return True

    monkeypatch.setattr(failure_alerts.FailureAlerts, "_send", send)
    sent_before, suppressed_before = count("sent"), count("suppressed")
    dispatcher = failure_alerts.FailureAlerts("https://alerts.example", 0.5, NetworkPolicy())
    try:
        dispatcher.submit(initial)
        assert first_sent.wait(2)
        latest = initial
        for _ in range(19):
            latest = replace(initial, event_id=uuid4())
            dispatcher.submit(latest)
        assert requests.get(timeout=2) == (initial, 0)
        assert requests.empty()
        assert count("suppressed") == suppressed_before + 19
        release.set()
        assert requests.get(timeout=2) == (latest, 19)
        wait_for_count("sent", sent_before + 2)
    finally:
        release.set()
        dispatcher.close()


def test_alert_url_obeys_delivery_ssrf_policy(caplog):
    before = count("error")
    dispatcher = failure_alerts.FailureAlerts(
        "https://127.0.0.1/alert?token=private", 60, NetworkPolicy(),
    )
    try:
        dispatcher.submit(alert())
        wait_for_count("error", before + 1)
        assert "token=private" not in caplog.text
    finally:
        dispatcher.close()


def test_blocked_transport_times_out_with_no_shutdown_wait(monkeypatch):
    release = threading.Event()
    finished = threading.Event()

    def blocked(_self, _item, _count):
        release.wait(2)
        finished.set()
        return True

    monkeypatch.setattr(failure_alerts.FailureAlerts, "_send", blocked)
    monkeypatch.setattr(failure_alerts, "ALERT_TIMEOUT_SECONDS", 0.05)
    before = count("error")
    dispatcher = failure_alerts.FailureAlerts("https://alerts.example", 60, NetworkPolicy())
    try:
        dispatcher.submit(alert())
        wait_for_count("error", before + 1)
        dispatcher.close()
        assert not finished.is_set()
    finally:
        release.set()
        dispatcher.close()
    assert finished.wait(2)


def test_delivery_alert_is_private_and_alert_5xx_cannot_change_committed_failure(
    database, monkeypatch, caplog,
):
    requests = Queue()
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/hook")
    monkeypatch.setattr(worker, "DELIVERY_SIGNING_SECRET", "original-signing-secret")

    def receive(request):
        requests.put(request)
        return httpx.Response(503)

    monkeypatch.setattr(
        failure_alerts, "SSRFProtectedTransport", lambda **_: httpx.MockTransport(receive),
    )
    with database.begin() as db:
        item = Event(event_type="test.failure?query-secret=private", payload={"private": "original-body"})
        db.add(item)
        db.flush()
        event_id = item.id

    error_before = count("error")
    dispatcher = failure_alerts.FailureAlerts(
        "https://alerts.example/hook?token=alert-token", 60, NetworkPolicy(),
    )

    class VerifyCommitted:
        def submit(self, item):
            with database() as db:
                assert db.get(Event, item.event_id).status == "failed"
            dispatcher.submit(item)

    try:
        claimed = worker.claim_events()
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(400))) as client:
            worker.deliver_event(*claimed[0], client=client, alerts=VerifyCommitted())

        request = requests.get(timeout=2)
        assert worker.SIGNATURE_HEADER not in request.headers
        data = json.loads(request.content)
        assert set(data) == {
            "event_id", "event_type", "attempts", "error_code", "occurred_at", "suppressed_count",
        }
        assert data["event_id"] == str(event_id)
        assert data["event_type"] == "test.failure"
        assert data["error_code"] == "http_4xx_client"
        assert data["suppressed_count"] == 0
        for secret in ("original-body", "original-signing-secret", "alert-token", "query-secret"):
            assert secret not in request.content.decode()
            assert secret not in caplog.text
        wait_for_count("error", error_before + 1)
        with database() as db:
            assert db.get(Event, event_id).status == "failed"
    finally:
        dispatcher.close()


@pytest.mark.parametrize("rollback", [False, True])
def test_lease_exhaustion_alert_is_only_submitted_after_commit(database, monkeypatch, rollback):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 1)
    with database.begin() as db:
        item = Event(
            event_type="test.expired", payload={}, status="processing", attempts=1,
            processing_started_at=now - timedelta(seconds=worker.PROCESSING_LEASE + 1),
        )
        db.add(item)
        db.flush()
        event_id = item.id

    submitted = []

    class ConfirmCommitted:
        def submit(self, item):
            with database() as db:
                assert db.get(Event, item.event_id).status == "failed"
            submitted.append(item)

    def fail(_session):
        raise RuntimeError("simulated failed commit")

    if rollback:
        sqlalchemy_event.listen(database, "before_commit", fail)
        try:
            with pytest.raises(RuntimeError, match="failed commit"):
                worker.claim_events(now=now, alerts=ConfirmCommitted())
        finally:
            sqlalchemy_event.remove(database, "before_commit", fail)
        assert submitted == []
        with database() as db:
            assert db.get(Event, event_id).status == "processing"
    else:
        assert worker.claim_events(now=now, alerts=ConfirmCommitted()) == []
        assert submitted == [failure_alerts.FailureAlert(
            event_id, "test.expired", 1, DeliveryErrorCode.MAX_ATTEMPTS_EXHAUSTED, now,
        )]


@pytest.mark.parametrize("enabled", [False, True])
def test_worker_only_dispatches_alerts_when_configured(database, monkeypatch, enabled):
    alert_url = "https://alerts.example/hook" if enabled else None
    monkeypatch.setattr(
        worker, "_worker_settings",
        replace(worker._worker_settings, failure_alert_webhook_url=alert_url),
    )
    monkeypatch.setattr(worker, "stopping", threading.Event())
    monkeypatch.setattr(worker, "start_worker_health_server", lambda: None)
    monkeypatch.setattr(worker, "start_worker_metrics_server", lambda: None)
    monkeypatch.setattr(worker, "refresh_queue_metrics", lambda: None)
    monkeypatch.setattr(worker, "EVENT_RETENTION_DAYS", 0)
    monkeypatch.setattr(worker.telemetry, "instrument_client", lambda _client: None)
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/hook")
    monkeypatch.setattr(
        worker, "build_delivery_client",
        lambda: httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(400))),
    )
    requests = Queue()
    with database.begin() as db:
        item = Event(event_type="test.worker", payload={})
        db.add(item)
        db.flush()
        event_id = item.id

    def receive(request):
        requests.put(json.loads(request.content))
        return httpx.Response(204)

    monkeypatch.setattr(
        failure_alerts, "SSRFProtectedTransport", lambda **_: httpx.MockTransport(receive),
    )
    claim_events = worker.claim_events

    def claim(**kwargs):
        claimed = claim_events(**kwargs)
        if not claimed:
            if enabled:
                assert requests.get(timeout=2)["event_id"] == str(event_id)
            worker.stopping.set()
        return claimed

    monkeypatch.setattr(worker, "claim_events", claim)
    worker.run_worker()

    assert requests.empty()
    with database() as db:
        assert db.get(Event, event_id).status == "failed"
