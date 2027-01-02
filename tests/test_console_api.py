from datetime import datetime, timedelta, timezone

from app.db.models import DeliveryAttempt, Event
from app.receiver.console_api import sanitize_target_origin


def test_sanitize_target_origin_strips_secrets_and_query():
    assert (
        sanitize_target_origin("https://user:pass@hooks.example.com:8443/webhook/secret?token=abc#frag")
        == "https://hooks.example.com:8443"
    )
    assert sanitize_target_origin("http://api:8000/webhooks/test") == "http://api:8000"
    assert sanitize_target_origin("ftp://invalid.example") == "unconfigured"


def test_list_events_supports_search_and_sort(client):
    first = client.post(
        "/v1/events",
        headers={"X-Request-ID": "req-alpha"},
        json={"event_type": "payment.succeeded", "payload": {"id": 1}},
    )
    second = client.post(
        "/v1/events",
        headers={"X-Request-ID": "req-beta"},
        json={"event_type": "order.created", "payload": {"id": 2}},
    )
    assert first.status_code == 202 and second.status_code == 202

    by_type = client.get("/v1/events?q=PAYMENT")
    assert by_type.status_code == 200
    assert by_type.json()["total"] == 1
    assert by_type.json()["items"][0]["event_type"] == "payment.succeeded"

    by_req = client.get("/v1/events?q=req-beta")
    assert by_req.status_code == 200
    assert by_req.json()["total"] == 1
    assert by_req.json()["items"][0]["request_id"] == "req-beta"

    oldest = client.get("/v1/events?sort=oldest")
    assert [item["event_type"] for item in oldest.json()["items"]] == ["payment.succeeded", "order.created"]


def test_console_attempts_and_analytics_summary(client, database):
    now = datetime.now(timezone.utc)
    with database() as db:
        delivered = Event(
            event_type="payment.succeeded",
            payload={"secret_payload": "do-not-expose"},
            status="delivered",
            attempts=1,
            created_at=now - timedelta(minutes=20),
            delivered_at=now - timedelta(minutes=19),
            request_id="req-deliv",
        )
        failed = Event(
            event_type="order.created",
            payload={"secret_payload": "also-hidden"},
            status="failed",
            attempts=3,
            last_error="Destination returned HTTP 503",
            created_at=now - timedelta(minutes=10),
            request_id="req-fail",
        )
        db.add_all([delivered, failed])
        db.flush()
        db.add_all(
            [
                DeliveryAttempt(
                    event_id=delivered.id,
                    attempt_number=1,
                    status="delivered",
                    started_at=now - timedelta(minutes=20),
                    completed_at=now - timedelta(minutes=20),
                    response_status=200,
                    duration_ms=85,
                ),
                DeliveryAttempt(
                    event_id=failed.id,
                    attempt_number=1,
                    status="retry_scheduled",
                    started_at=now - timedelta(minutes=10),
                    completed_at=now - timedelta(minutes=10),
                    next_retry_at=now - timedelta(minutes=9),
                    response_status=503,
                    error="Destination returned HTTP 503",
                    duration_ms=640,
                ),
                DeliveryAttempt(
                    event_id=failed.id,
                    attempt_number=2,
                    status="failed",
                    started_at=now - timedelta(minutes=8),
                    completed_at=now - timedelta(minutes=8),
                    response_status=500,
                    error="Destination returned HTTP 500",
                    duration_ms=2500,
                ),
            ]
        )
        db.commit()

    attempts = client.get("/v1/attempts?limit=10")
    assert attempts.status_code == 200
    body = attempts.json()
    assert body["total"] == 3
    assert "do-not-expose" not in attempts.text

    failed_only = client.get("/v1/attempts?status=failed")
    assert failed_only.json()["total"] == 1
    assert failed_only.json()["items"][0]["response_status"] == 500

    summary = client.get("/v1/analytics/summary?range=24h")
    assert summary.status_code == 200
    data = summary.json()
    assert data["totals"]["received"] == 2
    assert data["totals"]["delivered"] == 1
    assert data["totals"]["failed"] == 1
    assert data["delivery_rate"] == 50.0
    assert data["p95_latency_ms"] == 2500.0
    assert len(data["series"]) == 24
    assert len(data["recent_failures"]) == 1
    assert "do-not-expose" not in summary.text


def test_system_info_never_exposes_secrets(client, monkeypatch):
    monkeypatch.setenv("RELAYGRID_API_KEY", "super-secret-key-xyz")
    monkeypatch.delenv("RELAYGRID_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("DELIVERY_URL", "https://tok_user:tok_pass@hooks.example.com/private?secret=1")

    unauth = client.get("/v1/system/info")
    assert unauth.status_code == 401

    resp = client.get("/v1/system/info", headers={"X-API-Key": "super-secret-key-xyz"})
    assert resp.status_code == 200
    assert "super-secret-key-xyz" not in resp.text
    assert "tok_pass" not in resp.text
    assert "private" not in resp.text
