from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import text

from app.db.models import DeliveryAttempt, Event
from app.receiver import console_api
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
    assert data["p95_latency_ms"] == 2314.0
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


NOW = datetime(2026, 3, 15, 10, 30, tzinfo=timezone.utc)


@pytest.fixture
def frozen_now(monkeypatch):
    monkeypatch.setattr(console_api, "_utcnow", lambda: NOW)


def make_event(event_type="a", status="delivered", created_at=NOW, **values):
    return Event(
        event_type=event_type,
        payload={},
        status=status,
        created_at=created_at,
        **values,
    )


def summary(client, range_key="24h"):
    response = client.get(f"/v1/analytics/summary?range={range_key}")
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize("range_key,size", [("24h", 24), ("7d", 7), ("30d", 30)])
def test_analytics_empty_window(client, frozen_now, range_key, size):
    data = summary(client, range_key)

    assert len(data["series"]) == size
    assert set(data["totals"].values()) == {0}
    for field in ("delivery_rate", "retry_rate", "avg_latency_ms", "p95_latency_ms"):
        assert data[field] is None
    assert [b["percentage"] for b in data["latency_distribution"]] == [0.0] * 4
    assert data["top_event_types"] == []
    assert data["recent_failures"] == []


@pytest.mark.parametrize(
    "range_key,size,step",
    [
        ("24h", 24, timedelta(hours=1)),
        ("7d", 7, timedelta(days=1)),
        ("30d", 30, timedelta(days=1)),
    ],
)
def test_analytics_bucket_boundaries(
    client, database, frozen_now, range_key, size, step
):
    end = NOW.replace(minute=0)
    if range_key != "24h":
        end = end.replace(hour=0)
    end += step
    start = end - step * size
    tick = timedelta(microseconds=1)
    with database() as db:
        db.add_all(
            make_event(created_at=at)
            for at in (start - tick, start, start + step - tick, start + step,
                       end - tick, end)
        )
        db.commit()

    data = summary(client, range_key)
    received = [point["received"] for point in data["series"]]

    assert data["totals"]["received"] == 4
    assert (received[0], received[1], received[-1]) == (2, 1, 1)
    assert sum(received) == 4


def test_analytics_top_types_and_recent_failures(client, database, frozen_now):
    with database() as db:
        # type-0 has 10 events, type-1 has 9, ... type-9 has 1.
        for index in range(10):
            db.add_all(make_event(f"type-{index}") for _ in range(10 - index))
        db.add_all(
            make_event(
                "boom",
                status="failed",
                created_at=NOW - timedelta(minutes=minutes),
                last_error=str(minutes),
            )
            for minutes in range(7)
        )
        db.commit()

    data = summary(client)

    assert {row["event_type"] for row in data["top_event_types"]} == {
        "boom", *(f"type-{index}" for index in range(7)),
    }
    assert [row["count"] for row in data["top_event_types"]] == [
        10, 9, 8, 7, 7, 6, 5, 4,
    ]
    assert [row["last_error"] for row in data["recent_failures"]] == [
        "0", "1", "2", "3", "4",
    ]


def test_analytics_attempt_rates_and_latency(client, database, frozen_now):
    durations = [99, 100, 499, 500, 1999, 2000, None]
    statuses = ["delivered"] * 4 + ["retry_scheduled", "interrupted", "processing"]
    with database() as db:
        event = make_event()
        db.add(event)
        db.flush()
        db.add_all(
            DeliveryAttempt(
                event_id=event.id,
                attempt_number=number,
                status=status,
                started_at=NOW,
                duration_ms=duration,
            )
            for number, (status, duration) in enumerate(
                zip(statuses, durations, strict=True), start=1
            )
        )
        db.commit()

    data = summary(client)

    assert data["attempt_counts"] == {
        "delivered": 4,
        "retry_scheduled": 1,
        "failed": 0,
        "interrupted": 1,
        "processing": 1,
    }
    assert data["retry_rate"] == 28.6
    assert data["delivery_rate"] == 100.0
    assert data["avg_latency_ms"] == 866.2
    # Between 1999 and 2000: rank 0.95 * 5 = 4.75.
    assert data["p95_latency_ms"] == 1999.8
    assert [b["count"] for b in data["latency_distribution"]] == [1, 2, 2, 1]


def test_analytics_never_selects_payload(client, database, frozen_now):
    with database() as db:
        db.add(make_event(status="failed"))
        db.commit()
        engine = db.get_bind()
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    sqlalchemy_event.listen(engine, "before_cursor_execute", record)
    try:
        assert len(summary(client)["recent_failures"]) == 1
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", record)

    assert statements
    assert not any("payload" in statement for statement in statements)


@pytest.mark.postgres
@pytest.mark.parametrize("database", ["postgres"], indirect=True)
@pytest.mark.parametrize("zone", ["Asia/Kolkata", "America/St_Johns"])
@pytest.mark.parametrize("range_key", ["24h", "7d", "30d"])
def test_analytics_buckets_ignore_session_time_zone(
    client, database, frozen_now, zone, range_key
):
    def set_zone(dbapi_connection, record, proxy):
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f"SET TIME ZONE '{zone}'")

    sqlalchemy_event.listen(database.kw["bind"], "checkout", set_zone)
    with database() as db:
        assert db.scalar(text("SHOW TIME ZONE")) == zone
        db.add(make_event(created_at=NOW.replace(hour=0, minute=0)))
        db.commit()

    received = [point["received"] for point in summary(client, range_key)["series"]]

    # 00:00 UTC is ten hours before NOW, and the start of today.
    expected = -11 if range_key == "24h" else -1
    assert received[expected] == 1
    assert sum(received) == 1
