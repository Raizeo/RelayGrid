from urllib.parse import urlencode
from uuid import uuid4

import pytest
from datetime import datetime, timedelta, timezone

from app.db.models import DeliveryAttempt, Event
from app.delivery.errors import DeliveryErrorCode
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


def _seed_filtered_attempts(database):
    base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    with database() as db:
        ev_pay = Event(event_type="payment.failed", payload={"id": 1}, status="failed", attempts=4)
        ev_ord = Event(event_type="order.created", payload={"id": 2}, status="delivered", attempts=1, delivered_at=base - timedelta(minutes=15))
        db.add_all([ev_pay, ev_ord])
        db.flush()

        attempts = [
            DeliveryAttempt(
                event_id=ev_pay.id,
                attempt_number=1,
                status="retry_scheduled",
                started_at=base - timedelta(minutes=30),
                completed_at=base - timedelta(minutes=29),
                next_retry_at=base - timedelta(minutes=25),
                response_status=503,
                error="Upstream 503",
                error_code=DeliveryErrorCode.HTTP_5XX_SERVER.value,
                duration_ms=300,
            ),
            DeliveryAttempt(
                event_id=ev_pay.id,
                attempt_number=2,
                status="retry_scheduled",
                started_at=base - timedelta(minutes=20),
                completed_at=base - timedelta(minutes=19),
                next_retry_at=base - timedelta(minutes=15),
                response_status=None,
                error="Connect timeout",
                error_code=DeliveryErrorCode.CONNECT_TIMEOUT.value,
                duration_ms=5000,
            ),
            DeliveryAttempt(
                event_id=ev_pay.id,
                attempt_number=3,
                status="failed",
                started_at=base - timedelta(minutes=10),
                completed_at=base - timedelta(minutes=9),
                response_status=500,
                error="Upstream 500",
                error_code=DeliveryErrorCode.HTTP_5XX_SERVER.value,
                duration_ms=420,
            ),
            DeliveryAttempt(
                event_id=ev_pay.id,
                attempt_number=4,
                status="failed",
                started_at=base - timedelta(minutes=5),
                completed_at=base - timedelta(minutes=4),
                response_status=502,
                error="Upstream 502",
                error_code=DeliveryErrorCode.HTTP_5XX_SERVER.value,
                duration_ms=380,
            ),
            DeliveryAttempt(
                event_id=ev_ord.id,
                attempt_number=1,
                status="delivered",
                started_at=base - timedelta(minutes=15),
                completed_at=base - timedelta(minutes=15),
                response_status=200,
                duration_ms=95,
            ),
        ]
        db.add_all(attempts)
        db.commit()
        return base, str(ev_pay.id), str(ev_ord.id)


def test_console_attempts_filters_individually_and_combined(client, database):
    base, pay_id, ord_id = _seed_filtered_attempts(database)

    by_event = client.get(f"/v1/attempts?event_id={pay_id}")
    assert by_event.status_code == 200
    assert by_event.json()["total"] == 4
    assert {item["event_id"] for item in by_event.json()["items"]} == {pay_id}

    by_type = client.get("/v1/attempts?event_type=order.created")
    assert by_type.status_code == 200
    assert by_type.json()["total"] == 1
    assert [item["event_id"] for item in by_type.json()["items"]] == [ord_id]

    by_error_code = client.get("/v1/attempts?error_code=http_5xx_server")
    assert by_error_code.status_code == 200
    assert by_error_code.json()["total"] == 3
    assert [item["attempt_number"] for item in by_error_code.json()["items"]] == [4, 3, 1]

    # Time range using a non-UTC timezone offset (+05:30) to verify UTC normalization
    ist = timezone(timedelta(hours=5, minutes=30))
    after_ist = (base - timedelta(minutes=25)).astimezone(ist).isoformat()
    before_ist = (base - timedelta(minutes=12)).astimezone(ist).isoformat()
    by_range = client.get("/v1/attempts?" + urlencode({"started_after": after_ist, "started_before": before_ist}))
    assert by_range.status_code == 200
    assert by_range.json()["total"] == 2
    assert {item["status"] for item in by_range.json()["items"]} == {"delivered", "retry_scheduled"}

    # Combined filters across both DeliveryAttempt and Event tables
    combined = client.get(
        "/v1/attempts?"
        + urlencode(
            {
                "event_id": pay_id,
                "event_type": "payment.failed",
                "error_code": "http_5xx_server",
                "status": "failed",
                "started_after": (base - timedelta(minutes=12)).isoformat(),
                "started_before": base.isoformat(),
            }
        )
    )
    assert combined.status_code == 200
    body = combined.json()
    assert body["total"] == 2
    assert [item["attempt_number"] for item in body["items"]] == [4, 3]


@pytest.mark.parametrize(
    "params",
    [
        {"started_after": "2026-06-01T11:00:00"},
        {"started_before": "2026-06-01T12:00:00"},
        {
            "started_after": "2026-06-01T13:00:00Z",
            "started_before": "2026-06-01T12:00:00Z",
        },
        {"event_id": "not-a-uuid"},
        {"error_code": "not_a_real_error_code"},
        {"event_type": ""},
    ],
)
def test_console_attempts_rejects_invalid_filters(client, params):
    response = client.get("/v1/attempts?" + urlencode(params))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_console_attempts_cursor_pagination_and_filter_mismatch(client, database):
    base, pay_id, _ = _seed_filtered_attempts(database)
    base_filters = {
        "limit": 1,
        "status": "failed",
        "event_id": pay_id,
        "event_type": "payment.failed",
        "error_code": "http_5xx_server",
        "started_after": (base - timedelta(minutes=15)).isoformat(),
        "started_before": base.isoformat(),
    }

    page1 = client.get("/v1/attempts?" + urlencode(base_filters))
    assert page1.status_code == 200
    p1 = page1.json()
    assert p1["total"] == 2
    assert p1["has_more"] is True
    assert p1["next_cursor"] is not None
    assert [item["attempt_number"] for item in p1["items"]] == [4]

    cursor = p1["next_cursor"]
    page2 = client.get("/v1/attempts?" + urlencode({**base_filters, "cursor": cursor}))
    assert page2.status_code == 200
    p2 = page2.json()
    assert p2["total"] == 2
    assert p2["has_more"] is False
    assert p2["next_cursor"] is None
    assert [item["attempt_number"] for item in p2["items"]] == [3]

    # Reusing the cursor with any changed filter must fail with HTTP 422
    mismatches = [
        {"status": "delivered"},
        {"event_id": str(uuid4())},
        {"event_type": "order.created"},
        {"error_code": "connect_timeout"},
        {"started_after": (base - timedelta(minutes=20)).isoformat()},
        {"started_before": (base - timedelta(minutes=1)).isoformat()},
    ]
    for override in mismatches:
        bad = client.get("/v1/attempts?" + urlencode({**base_filters, **override, "cursor": cursor}))
        assert bad.status_code == 422, f"Expected 422 for override {override}, got {bad.status_code}"
        assert bad.json()["error"]["code"] == "validation_error"
