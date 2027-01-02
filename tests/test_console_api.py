from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import event as sa_event

from app.db.models import DeliveryAttempt, Event
from app.receiver.console_api import sanitize_target_origin


def _seed_attempts(database, count=5):
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    statuses = ["failed", "failed", "delivered", "failed", "delivered"]
    with database() as db:
        event = Event(
            event_type="order.created",
            payload={"index": 0},
            status="pending",
            attempts=count,
            created_at=now,
            request_id="req-attempts",
        )
        db.add(event)
        db.flush()
        attempts = []
        for index in range(count):
            status = statuses[index % len(statuses)]
            attempts.append(
                DeliveryAttempt(
                    event_id=event.id,
                    attempt_number=index + 1,
                    status=status,
                    started_at=now - timedelta(minutes=index),
                    completed_at=now - timedelta(minutes=index),
                    response_status=500 if status == "failed" else 200,
                    error="failed" if status == "failed" else None,
                    duration_ms=100 + index,
                )
            )
        db.add_all(attempts)
        db.commit()
        return str(event.id), [str(attempt.id) for attempt in attempts]


@contextmanager
def _capture_statements(database):
    with database() as db:
        engine = db.get_bind()
    statements = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    sa_event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        sa_event.remove(engine, "before_cursor_execute", before_cursor_execute)


def _flip_char(value, index=0):
    replacement = "A" if value[index] != "A" else "B"
    return value[:index] + replacement + value[index + 1 :]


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


def test_attempts_signed_cursor_paginates(client, database):
    _, attempt_ids = _seed_attempts(database, 5)

    collected = []
    cursor = None
    pages = 0
    while True:
        params = {"limit": 2}
        if cursor is not None:
            params["cursor"] = cursor
        response = client.get("/v1/attempts", params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total"] == 5
        collected.extend(item["id"] for item in body["items"])
        pages += 1
        if not body["has_more"]:
            assert body["next_cursor"] is None
            break
        cursor = body["next_cursor"]
        assert cursor
        assert pages < 10

    assert pages == 3
    assert collected == attempt_ids


def test_attempts_cursor_binds_status_filter_and_rejects_invalid_tokens(client, database):
    _, attempt_ids = _seed_attempts(database, 5)

    first = client.get("/v1/attempts", params={"limit": 2, "status": "failed"})
    assert first.status_code == 200
    body = first.json()
    assert body["total"] == 3
    assert [item["id"] for item in body["items"]] == [attempt_ids[0], attempt_ids[1]]
    token = body["next_cursor"]
    assert token

    second = client.get(
        "/v1/attempts",
        params={"limit": 2, "status": "failed", "cursor": token},
    )
    assert second.status_code == 200
    second_body = second.json()
    assert second_body["total"] == 3
    assert [item["id"] for item in second_body["items"]] == [attempt_ids[3]]
    assert second_body["has_more"] is False

    payload_part, signature_part = token.split(".")
    cases = [
        (
            "changed-status",
            {"limit": 2, "status": "delivered", "cursor": token},
        ),
        ("removed-status", {"limit": 2, "cursor": token}),
        (
            "tampered-signature",
            {
                "limit": 2,
                "status": "failed",
                "cursor": payload_part + "." + _flip_char(signature_part),
            },
        ),
        (
            "tampered-payload",
            {
                "limit": 2,
                "status": "failed",
                "cursor": _flip_char(payload_part) + "." + signature_part,
            },
        ),
        (
            "oversized",
            {"limit": 2, "status": "failed", "cursor": "a" * 2049},
        ),
    ]
    for label, params in cases:
        response = client.get(
            "/v1/attempts",
            params=params,
            headers={"X-Request-ID": f"attempt-cursor-{label}"},
        )
        assert response.status_code == 422, label
        assert response.headers["X-Request-ID"] == f"attempt-cursor-{label}"
        error_body = response.json()
        assert set(error_body) == {"error"}, label
        assert error_body["error"]["code"] == "validation_error", label
        assert error_body["error"]["request_id"] == f"attempt-cursor-{label}"
        assert error_body["error"]["details"][0]["loc"] == ["query", "cursor"]


def test_attempts_include_total_false_skips_count_query(client, database):
    _seed_attempts(database, 5)

    with _capture_statements(database) as statements:
        first = client.get("/v1/attempts", params={"limit": 2, "include_total": "false"})
        assert first.status_code == 200
        body = first.json()
        assert body["total"] is None
        assert body["has_more"] is True
        assert body["next_cursor"]
        assert len(body["items"]) == 2
        assert any(
            "from delivery_attempts" in statement.lower() for statement in statements
        ), statements
        assert not any("count(" in statement.lower() for statement in statements), statements

        statements.clear()
        second = client.get(
            "/v1/attempts",
            params={
                "limit": 2,
                "include_total": "false",
                "cursor": body["next_cursor"],
            },
        )
        assert second.status_code == 200
        second_body = second.json()
        assert second_body["total"] is None
        assert len(second_body["items"]) == 2
        assert any(
            "from delivery_attempts" in statement.lower() for statement in statements
        ), statements
        assert not any("count(" in statement.lower() for statement in statements), statements

        statements.clear()
        default = client.get("/v1/attempts", params={"limit": 2})
        assert default.status_code == 200
        assert default.json()["total"] == 5
        assert any("count(" in statement.lower() for statement in statements), statements


def test_cursors_are_bound_to_endpoint(client, database):
    _seed_attempts(database, 2)
    created = client.post(
        "/v1/events",
        json={"event_type": "order.created", "payload": {"index": 1}},
    )
    assert created.status_code == 202

    events_page = client.get("/v1/events", params={"limit": 1})
    assert events_page.status_code == 200
    events_token = events_page.json()["next_cursor"]
    assert events_token

    attempts_page = client.get("/v1/attempts", params={"limit": 1})
    assert attempts_page.status_code == 200
    attempts_token = attempts_page.json()["next_cursor"]
    assert attempts_token

    cross_attempts = client.get(
        "/v1/attempts",
        params={"limit": 1, "cursor": events_token},
        headers={"X-Request-ID": "cross-attempts"},
    )
    assert cross_attempts.status_code == 422
    assert cross_attempts.headers["X-Request-ID"] == "cross-attempts"
    error_body = cross_attempts.json()
    assert error_body["error"]["code"] == "validation_error"
    assert error_body["error"]["details"][0]["loc"] == ["query", "cursor"]

    cross_events = client.get(
        "/v1/events",
        params={"limit": 1, "cursor": attempts_token},
        headers={"X-Request-ID": "cross-events"},
    )
    assert cross_events.status_code == 422
    assert cross_events.headers["X-Request-ID"] == "cross-events"
    error_body = cross_events.json()
    assert error_body["error"]["code"] == "validation_error"
    assert error_body["error"]["details"][0]["loc"] == ["query", "cursor"]
