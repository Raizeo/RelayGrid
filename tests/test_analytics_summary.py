from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from sqlalchemy import event, insert

from app.db.models import DeliveryAttempt, Event
from app.receiver import console_api


class FixedTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 3, 1, 12, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize(("window", "size"), [("24h", 24), ("7d", 7), ("30d", 30)])
def test_empty_analytics(client, window, size):
    response = client.get("/v1/analytics/summary", params={"range": window})
    assert response.status_code == 200
    body = response.json()
    assert len(body["series"]) == size
    assert not any(body["totals"].values())
    assert not any(body["attempt_counts"].values())
    assert body["delivery_rate"] is body["retry_rate"] is None
    assert body["avg_latency_ms"] is body["p95_latency_ms"] is None
    assert body["recent_failures"] == body["top_event_types"] == []
    assert all(bucket["percentage"] == 0 for bucket in body["latency_distribution"])


def test_analytics_window_edges_and_latency(client, database, monkeypatch):
    monkeypatch.setattr(console_api, "datetime", FixedTime)
    end = FixedTime.now().replace(minute=0) + timedelta(hours=1)
    start = end - timedelta(days=1)
    tick = timedelta(microseconds=1)
    with database() as db:
        for at in (
            start - tick,
            start,
            start + timedelta(hours=1) - tick,
            start + timedelta(hours=1),
            end - tick,
            end,
        ):
            db.add(
                Event(
                    event_type="order",
                    payload={},
                    status="delivered",
                    created_at=at,
                    delivered_at=at,
                )
            )
        db.flush()
        parent = db.query(Event).first()
        for n, duration in enumerate([-1, 99, 100, 499, 500, 1999, 2000, None], 1):
            db.add(
                DeliveryAttempt(
                    event_id=parent.id,
                    attempt_number=n,
                    started_at=start,
                    completed_at=start,
                    status="interrupted" if n == 1 else "delivered",
                    duration_ms=duration,
                )
            )
        db.add(
            DeliveryAttempt(
                event_id=parent.id,
                attempt_number=9,
                started_at=end,
                completed_at=end,
                status="failed",
                duration_ms=9999,
            )
        )
        db.commit()

    body = client.get("/v1/analytics/summary").json()
    assert body["totals"]["received"] == 4
    assert body["delivery_rate"] == 100.0
    assert [item["received"] for item in body["series"]] == [2, 1] + [0] * 21 + [1]
    assert body["retry_rate"] == 12.5
    assert body["avg_latency_ms"] == 742.4
    assert body["p95_latency_ms"] == 2000
    assert [item["count"] for item in body["latency_distribution"]] == [2, 2, 2, 1]


def test_analytics_bounds_rows_with_tied_types_and_failures(
    client, database, monkeypatch
):
    monkeypatch.setattr(console_api, "datetime", FixedTime)
    at = FixedTime.now()
    with database() as db:
        db.execute(
            insert(Event),
            [
                dict(
                    id=UUID(int=i),
                    payload={},
                    event_type=f"type-{i % 100:02}",
                    status="failed" if i % 2 else "delivered",
                    created_at=at,
                    delivered_at=None if i % 2 else at,
                )
                for i in range(1, 1001)
            ],
        )
        db.execute(
            insert(DeliveryAttempt),
            [
                dict(
                    event_id=UUID(int=i),
                    attempt_number=1,
                    started_at=at,
                    completed_at=at,
                    duration_ms=i,
                    status="delivered",
                )
                for i in range(1, 1001)
            ],
        )
        db.commit()

    # Count actual rows returned to Python, including scalar and projection queries.
    sizes = []

    def measure(state):
        result = state.invoke_statement().freeze()
        sizes.append(len(result.data))
        return result()

    event.listen(database, "do_orm_execute", measure)
    try:
        body = client.get("/v1/analytics/summary?range=30d").json()
    finally:
        event.remove(database, "do_orm_execute", measure)
    assert 0 < sum(sizes) <= 30 + 8 + 5 + 2
    assert body["delivery_rate"] == 50
    assert body["totals"]["received"] == 1000
    assert body["series"][-1]["failed"] == 500
    assert body["attempt_counts"]["delivered"] == 1000
    assert body["p95_latency_ms"] == 950
    assert body["avg_latency_ms"] == 500.5
    assert [row["event_type"] for row in body["top_event_types"]] == [
        f"type-{i:02}" for i in range(8)
    ]
    assert body["top_event_types"][1] == {
        "event_type": "type-01",
        "count": 10,
        "delivered": 0,
        "failed": 10,
        "share": 1.0,
    }
    assert [row["id"] for row in body["recent_failures"]] == [
        str(UUID(int=i)) for i in (999, 997, 995, 993, 991)
    ]
