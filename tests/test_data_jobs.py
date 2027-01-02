"""Tests for tenant-scoped data export and deletion workflows (issue #167)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import data_jobs
from app.db.database import get_db
from app.db.models import AuditLog, DataJob, DeliveryAttempt, Event, Tenant
from app.receiver import main as receiver


@pytest.fixture
def tenant_env(database, monkeypatch, tmp_path):
    """Configure admin auth, isolated export directory, and SessionLocal for data jobs."""
    monkeypatch.setenv("RELAYGRID_API_KEY", "test-legacy-secret")
    monkeypatch.setenv("RELAYGRID_ADMIN_API_KEY", "test-admin-secret")
    monkeypatch.setenv("RELAYGRID_AUTH_DISABLED", "false")
    export_dir = tmp_path / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATA_EXPORT_DIRECTORY", str(export_dir))
    monkeypatch.setattr(data_jobs, "SessionLocal", database)

    def override_get_db():
        with database() as db:
            yield db

    receiver.app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(receiver.app) as client:
            yield client, database, export_dir
    finally:
        receiver.app.dependency_overrides.clear()


def _create_tenant(client: TestClient, name: str) -> dict:
    response = client.post(
        "/v1/admin/tenants",
        json={"name": name},
        headers={"X-Admin-Key": "test-admin-secret"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _run_until_idle(max_steps: int = 20) -> int:
    steps = 0
    while steps < max_steps and data_jobs.process_one_data_job():
        steps += 1
    return steps


def _parse_ndjson(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_cross_tenant_isolation_for_events_jobs_and_artifacts(tenant_env):
    client, database, _ = tenant_env
    tenant_a = _create_tenant(client, "alpha")
    tenant_b = _create_tenant(client, "beta")
    headers_a = {"X-API-Key": tenant_a["api_key"]}
    headers_b = {"X-API-Key": tenant_b["api_key"]}

    evt_a = client.post(
        "/v1/events",
        json={"event_type": "order.created", "payload": {"tenant": "alpha"}},
        headers=headers_a,
    )
    assert evt_a.status_code == 202
    evt_a_id = evt_a.json()["id"]

    evt_b = client.post(
        "/v1/events",
        json={"event_type": "order.created", "payload": {"tenant": "beta"}},
        headers=headers_b,
    )
    assert evt_b.status_code == 202

    # Tenant B cannot read tenant A's event
    assert client.get(f"/v1/events/{evt_a_id}", headers=headers_b).status_code == 404
    assert client.get("/v1/events", headers=headers_b).json()["total"] == 1

    # Add a delivery attempt and replay lineage for tenant A
    with database() as db:
        now = datetime.now(timezone.utc)
        db.add(
            DeliveryAttempt(
                event_id=UUID(evt_a_id),
                attempt_number=1,
                status="delivered",
                response_status=200,
                duration_ms=42,
                started_at=now,
                completed_at=now,
            )
        )
        db.commit()
    replay = client.post(f"/v1/events/{evt_a_id}/replay", headers=headers_a)
    assert replay.status_code == 202
    replay_id = replay.json()["id"]

    # Create export job for tenant A
    job_resp = client.post("/v1/data-jobs", json={"kind": "export"}, headers=headers_a)
    assert job_resp.status_code == 202
    job_id = job_resp.json()["id"]

    # Duplicate active job for same tenant is rejected
    assert client.post("/v1/data-jobs", json={"kind": "export"}, headers=headers_a).status_code == 409

    # Tenant B cannot view or download tenant A's job
    assert client.get(f"/v1/data-jobs/{job_id}", headers=headers_b).status_code == 404
    assert client.get(f"/v1/data-jobs/{job_id}/artifact", headers=headers_b).status_code == 404

    _run_until_idle()

    status = client.get(f"/v1/data-jobs/{job_id}", headers=headers_a)
    assert status.status_code == 200
    body = status.json()
    assert body["status"] == "completed"
    assert body["resources_processed"] == {"events": 2, "attempts": 1}
    assert body["artifact_sha256"]
    assert body["artifact_bytes"] > 0
    assert body["artifact_url"] == f"/v1/data-jobs/{job_id}/artifact"

    # Tenant B still cannot download completed artifact
    assert client.get(f"/v1/data-jobs/{job_id}/artifact", headers=headers_b).status_code == 404

    # Tenant A downloads artifact and verifies checksum and contents
    artifact = client.get(f"/v1/data-jobs/{job_id}/artifact", headers=headers_a)
    assert artifact.status_code == 200
    assert artifact.headers["etag"] == f'"sha256-{body["artifact_sha256"]}"'
    assert hashlib.sha256(artifact.content).hexdigest() == body["artifact_sha256"]

    # No credentials or unrelated tenant data in export
    assert tenant_a["api_key"] not in artifact.text
    assert tenant_b["api_key"] not in artifact.text
    assert '"beta"' not in artifact.text

    records = _parse_ndjson(artifact.text)
    assert [r for r in records if r["record_type"] == "metadata"] == [
        {"record_type": "metadata", "format_version": data_jobs.EXPORT_FORMAT_VERSION}
    ]
    exported_event_ids = {r["id"] for r in records if r["record_type"] == "event"}
    assert exported_event_ids == {evt_a_id, replay_id}
    assert len([r for r in records if r["record_type"] == "attempt"]) == 1
    assert any(
        r["record_type"] == "replay_lineage"
        and r["original_event_id"] == evt_a_id
        and r["replayed_event_id"] == replay_id
        for r in records
    )


def test_multi_page_export_and_expiry_cleanup(tenant_env):
    client, database, export_dir = tenant_env
    tenant = _create_tenant(client, "pager")
    headers = {"X-API-Key": tenant["api_key"]}
    tenant_id = UUID(tenant["tenant_id"])

    # Create more events than JOB_BATCH_SIZE to force multiple pages
    total_events = data_jobs.JOB_BATCH_SIZE * 2 + 5
    with database() as db:
        db.add_all(
            Event(
                tenant_id=tenant_id,
                event_type="bulk.item",
                payload={"idx": i},
            )
            for i in range(total_events)
        )
        db.commit()

    job_resp = client.post("/v1/data-jobs", json={"kind": "export"}, headers=headers)
    assert job_resp.status_code == 202
    job_id = job_resp.json()["id"]

    steps = _run_until_idle(max_steps=10)
    assert steps >= 4  # 3 pages + finalization

    artifact = client.get(f"/v1/data-jobs/{job_id}/artifact", headers=headers)
    assert artifact.status_code == 200
    records = _parse_ndjson(artifact.text)
    assert len([r for r in records if r["record_type"] == "metadata"]) == 1
    assert len([r for r in records if r["record_type"] == "event"]) == total_events
    assert not (export_dir / job_id).exists()  # temp chunk dir removed

    # Expire artifact and verify 410 + cleanup
    with database() as db:
        job = db.get(DataJob, UUID(job_id))
        job.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()

    assert client.get(f"/v1/data-jobs/{job_id}/artifact", headers=headers).status_code == 410
    assert data_jobs.cleanup_expired_exports() == 1
    assert not (export_dir / f"{job_id}.ndjson").exists()
    assert client.get(f"/v1/data-jobs/{job_id}", headers=headers).json()["status"] == "expired"


def test_deletion_is_idempotent_retains_audit_logs_and_respects_legal_hold(tenant_env):
    client, database, _ = tenant_env
    tenant_a = _create_tenant(client, "deleter")
    tenant_b = _create_tenant(client, "keeper")
    headers_a = {"X-API-Key": tenant_a["api_key"]}
    headers_b = {"X-API-Key": tenant_b["api_key"]}
    tenant_a_id = UUID(tenant_a["tenant_id"])

    # confirm_delete must be true
    assert client.post("/v1/data-jobs", json={"kind": "delete"}, headers=headers_a).status_code == 422

    evt_a = client.post(
        "/v1/events",
        json={"event_type": "user.secret", "payload": {"secret": "do-not-retain"}},
        headers=headers_a,
    ).json()["id"]
    client.post("/v1/events", json={"event_type": "user.keep", "payload": {"ok": True}}, headers=headers_b)

    with database() as db:
        now = datetime.now(timezone.utc)
        db.add(
            DeliveryAttempt(
                event_id=UUID(evt_a),
                attempt_number=1,
                status="failed",
                started_at=now,
                completed_at=now,
            )
        )
        db.commit()

    # Enable legal hold -> deletion creation blocked
    hold_on = client.put(
        f"/v1/admin/tenants/{tenant_a['tenant_id']}/legal-hold",
        json={"enabled": True},
        headers={"X-Admin-Key": "test-admin-secret"},
    )
    assert hold_on.status_code == 204
    assert (
        client.post(
            "/v1/data-jobs",
            json={"kind": "delete", "confirm_delete": True},
            headers=headers_a,
        ).status_code
        == 409
    )

    # Disable legal hold -> deletion succeeds
    hold_off = client.put(
        f"/v1/admin/tenants/{tenant_a['tenant_id']}/legal-hold",
        json={"enabled": False},
        headers={"X-Admin-Key": "test-admin-secret"},
    )
    assert hold_off.status_code == 204

    del_resp = client.post(
        "/v1/data-jobs",
        json={"kind": "delete", "confirm_delete": True},
        headers=headers_a,
    )
    assert del_resp.status_code == 202
    del_id = del_resp.json()["id"]

    _run_until_idle()

    status = client.get(f"/v1/data-jobs/{del_id}", headers=headers_a).json()
    assert status["status"] == "completed"
    assert status["resources_processed"]["events"] == 1
    assert status["resources_processed"]["attempts"] == 1
    assert status["resources_processed"]["destinations"] == 0

    # Tenant B's data is untouched
    assert client.get("/v1/events", headers=headers_b).json()["total"] == 1
    assert client.get("/v1/events", headers=headers_a).json()["total"] == 0

    # Verify audit logs retained and contain no payload or credential
    with database() as db:
        audits = db.scalars(select(AuditLog).where(AuditLog.tenant_id == tenant_a_id)).all()
        actions = {a.action for a in audits}
        assert "data.delete.requested" in actions
        assert "data.delete.completed" in actions
        for audit in audits:
            serialized = json.dumps(audit.audit_metadata)
            assert "do-not-retain" not in serialized
            assert tenant_a["api_key"] not in serialized
        assert db.scalar(select(func.count()).select_from(DeliveryAttempt).where(DeliveryAttempt.event_id == UUID(evt_a))) == 0

    # Second deletion is idempotent and reports explicit zeros
    del_resp_2 = client.post(
        "/v1/data-jobs",
        json={"kind": "delete", "confirm_delete": True},
        headers=headers_a,
    )
    assert del_resp_2.status_code == 202
    _run_until_idle()
    status_2 = client.get(f"/v1/data-jobs/{del_resp_2.json()['id']}", headers=headers_a).json()
    assert status_2["status"] == "completed"
    assert status_2["resources_processed"] == {
        "events": 0,
        "attempts": 0,
        "audit_records_retained": 0,
        "destinations": 0,
    }


def test_job_failure_retries_and_never_marks_complete(tenant_env, monkeypatch):
    client, database, _ = tenant_env
    tenant = _create_tenant(client, "flaky")
    headers = {"X-API-Key": tenant["api_key"]}

    job_resp = client.post("/v1/data-jobs", json={"kind": "export"}, headers=headers)
    assert job_resp.status_code == 202
    job_id = UUID(job_resp.json()["id"])

    def boom(*_args, **_kwargs):
        raise RuntimeError("disk_full")

    monkeypatch.setattr(data_jobs, "_process_batch", boom)

    for attempt in range(data_jobs.JOB_MAX_ATTEMPTS):
        with database() as db:
            job = db.get(DataJob, job_id)
            job.lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
        assert data_jobs.process_one_data_job() is True

        with database() as db:
            job = db.get(DataJob, job_id)
            if attempt < data_jobs.JOB_MAX_ATTEMPTS - 1:
                assert job.status == "pending"
            else:
                assert job.status == "failed"
                assert job.failure_code == "job_processing_error"

    with database() as db:
        failed_audit = db.scalar(
            select(AuditLog).where(
                AuditLog.tenant_id == UUID(tenant["tenant_id"]),
                AuditLog.action == "data.export.failed",
            )
        )
        assert failed_audit is not None
        assert failed_audit.audit_metadata == {"failure_code": "job_processing_error"}


def test_revoked_credential_cannot_access_jobs_and_legal_hold_mid_job_fails(tenant_env):
    client, database, _ = tenant_env
    tenant = _create_tenant(client, "revoked")
    headers = {"X-API-Key": tenant["api_key"]}

    job_resp = client.post(
        "/v1/data-jobs",
        json={"kind": "delete", "confirm_delete": True},
        headers=headers,
    )
    assert job_resp.status_code == 202
    job_id = job_resp.json()["id"]

    # Revoke credential
    revoke = client.post(
        f"/v1/admin/credentials/{tenant['credential_id']}/revoke",
        headers={"X-Admin-Key": "test-admin-secret"},
    )
    assert revoke.status_code == 204
    assert client.get(f"/v1/data-jobs/{job_id}", headers=headers).status_code == 401

    # Enable legal hold after job creation; worker must fail with legal_hold
    with database() as db:
        t = db.get(Tenant, UUID(tenant["tenant_id"]))
        t.legal_hold = True
        db.commit()

    for _ in range(data_jobs.JOB_MAX_ATTEMPTS):
        with database() as db:
            job = db.get(DataJob, UUID(job_id))
            job.lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
        data_jobs.process_one_data_job()

    with database() as db:
        job = db.get(DataJob, UUID(job_id))
        assert job.status == "failed"
        assert job.failure_code == "legal_hold"
