import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event as sqlalchemy_event, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.db.models import AuditLog, Event
from app.db.verify_audit_log import verify_audit_log_chain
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
    item = response.json()["items"][0]
    assert item["seq"] == 1
    assert len(item["entry_hash"]) == 64


def test_audit_log_rejects_naive_and_inverted_time_filters(client):
    for param in ("occurred_after", "occurred_before"):
        response = client.get(
            "/v1/audit-logs",
            params={param: "2026-01-01T00:00:00"},
        )
        assert response.status_code == 422
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == "validation_error"

    now = datetime.now(timezone.utc)
    inverted = client.get(
        "/v1/audit-logs",
        params={
            "occurred_after": (now + timedelta(minutes=5)).isoformat(),
            "occurred_before": (now - timedelta(minutes=5)).isoformat(),
        },
    )
    assert inverted.status_code == 422
    body = inverted.json()
    assert "error" in body
    assert body["error"]["code"] == "validation_error"


def test_audit_log_verifier_and_cli_detect_tampering(tmp_path):
    db_path = tmp_path / "audit_cli.sqlite"
    db_url = f"sqlite:///{db_path}"
    engine = create_engine(db_url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    secret_id = str(uuid4())
    replayed_id = str(uuid4())
    try:
        with factory() as db:
            db.add(
                AuditLog(
                    action="event.replayed",
                    resource_type="event",
                    resource_id=secret_id,
                    request_id="req-cli-1",
                    audit_metadata={
                        "original_event_id": secret_id,
                        "replayed_event_id": replayed_id,
                    },
                )
            )
            db.commit()
            valid = verify_audit_log_chain(db)
            assert valid.ok is True
            assert valid.checked_count == 1
            assert valid.failure is None

        env = {**os.environ, "DATABASE_URL": db_url}
        ok_run = subprocess.run(
            [sys.executable, "-m", "app.db.verify_audit_log"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert ok_run.returncode == 0, ok_run.stderr
        assert "audit_log_chain=ok checked=1" in ok_run.stdout

        tampered_marker = str(uuid4())
        with factory() as db:
            row = db.scalar(select(AuditLog).where(AuditLog.seq == 1))
            row.audit_metadata = {
                "original_event_id": tampered_marker,
                "replayed_event_id": replayed_id,
            }
            db.commit()
            row_id = str(row.id)
            bad = verify_audit_log_chain(db)
            assert bad.ok is False
            assert bad.failure is not None
            assert bad.failure.reason == "entry_hash_mismatch"
            assert bad.failure.seq == 1
            assert bad.failure.id == row_id
            assert tampered_marker not in repr(bad)

        bad_run = subprocess.run(
            [sys.executable, "-m", "app.db.verify_audit_log"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_run.returncode == 1
        assert "audit_log_chain=failed" in bad_run.stdout
        assert "reason=entry_hash_mismatch" in bad_run.stdout
        assert "seq=1" in bad_run.stdout
        assert f"id={row_id}" in bad_run.stdout
        assert tampered_marker not in bad_run.stdout
        assert replayed_id not in bad_run.stdout
    finally:
        engine.dispose()


def test_audit_metadata_helper_rejects_unapproved_fields():
    with pytest.raises(ValueError, match="unsupported field"):
        receiver.make_audit_log(
            action=receiver.AuditAction.EVENT_REPLAYED,
            resource_type="event",
            resource_id="event-id",
            request_id="request-id",
            metadata={"payload": "must-not-be-stored"},
        )
