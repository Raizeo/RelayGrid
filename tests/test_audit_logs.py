from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event as sqlalchemy_event, func, select
from sqlalchemy.exc import SQLAlchemyError

from app.db.models import AuditLog, Event
from app.receiver import main as receiver


def create_event(client, event_type: str = "audit.test") -> str:
    response = client.post(
        "/v1/events",
        json={"event_type": event_type, "payload": {"private": "payload-value"}},
    )
    assert response.status_code == 202
    return response.json()["id"]


def test_replay_writes_allowlisted_audit_record(client, database):
    original_id = create_event(client)
    response = client.post(
        f"/v1/events/{original_id}/replay",
        headers={"X-Request-ID": "audit-replay-request"},
    )

    assert response.status_code == 202
    replay_id = response.json()["id"]
    with database() as db:
        record = db.scalar(select(AuditLog))

    assert record is not None
    assert record.action == "event.replayed"
    assert record.resource_type == "event"
    assert record.resource_id == original_id
    assert record.actor_id is None
    assert record.request_id == "audit-replay-request"
    assert record.audit_metadata == {
        "original_event_id": original_id,
        "replayed_event_id": replay_id,
    }
    assert "payload" not in record.audit_metadata


def test_audit_insert_failure_rolls_back_replayed_event(client, database):
    original_id = create_event(client)
    engine = database.kw["bind"]

    def fail_audit_insert(_conn, _cursor, statement, _params, _context, _many):
        if statement.lstrip().upper().startswith("INSERT INTO AUDIT_LOGS"):
            raise SQLAlchemyError("injected audit insert failure")

    sqlalchemy_event.listen(engine, "before_cursor_execute", fail_audit_insert)
    try:
        response = client.post(f"/v1/events/{original_id}/replay")
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", fail_audit_insert)

    assert response.status_code == 500
    with database() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == 1
        assert db.scalar(select(func.count()).select_from(AuditLog)) == 0


def test_audit_logs_are_authenticated_filtered_and_paginated(client, monkeypatch):
    original_id = create_event(client, "audit.filtered")
    for _ in range(2):
        assert client.post(f"/v1/events/{original_id}/replay").status_code == 202

    query = f"/v1/audit-logs?action=event.replayed&resource_id={original_id}&limit=1"
    first = client.get(query)
    second = client.get(query + "&offset=1")

    assert first.status_code == 200
    assert first.json()["total"] == 2
    assert len(first.json()["items"]) == 1
    assert second.status_code == 200
    assert second.json()["items"][0]["id"] != first.json()["items"][0]["id"]
    assert set(first.json()["items"][0]["metadata"]) == {
        "original_event_id",
        "replayed_event_id",
    }
    assert "payload" not in first.json()["items"][0]
    assert "api_key" not in first.text.lower()
    assert client.get("/v1/audit-logs?limit=201").status_code == 422

    monkeypatch.setenv("RELAYGRID_API_KEY", "audit-api-key")
    monkeypatch.delenv("RELAYGRID_AUTH_DISABLED", raising=False)
    assert client.get("/v1/audit-logs").status_code == 401


def test_audit_log_supports_time_range_filters(client):
    original_id = create_event(client, "audit.time")
    assert client.post(f"/v1/events/{original_id}/replay").status_code == 202
    now = datetime.now(timezone.utc)
    lower = (now - timedelta(minutes=1)).isoformat()
    upper = (now + timedelta(minutes=1)).isoformat()

    response = client.get(
        "/v1/audit-logs",
        params={"occurred_after": lower, "occurred_before": upper},
    )

    assert response.status_code == 200
    assert response.json()["total"] == 1


def test_audit_metadata_helper_rejects_unapproved_fields():
    with pytest.raises(ValueError, match="unsupported field"):
        receiver.make_audit_log(
            action=receiver.AuditAction.EVENT_REPLAYED,
            resource_type="event",
            resource_id="event-id",
            request_id="request-id",
            metadata={"payload": "must-not-be-stored"},
        )
    with pytest.raises(ValueError, match="requires schema_id and version"):
        receiver.make_audit_log(
            action=receiver.AuditAction.SCHEMA_VERSION_CREATED,
            resource_type="schema",
            resource_id="order",
            request_id="request-id",
            metadata={"schema_id": "order"},
        )
