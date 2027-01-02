"""Bounded, restartable tenant export and deletion job processing."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.db.database import SessionLocal
from app.db.models import AuditLog, DataJob, DeliveryAttempt, Event, Tenant

JOB_BATCH_SIZE = 20
JOB_MAX_ATTEMPTS = 5
JOB_LEASE_SECONDS = 120
EXPORT_TTL = timedelta(hours=24)
EXPORT_FORMAT_VERSION = 1


def export_directory() -> Path:
    path = Path(os.getenv("DATA_EXPORT_DIRECTORY", "./data-exports")).resolve()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:
        pass
    return path


def _job_audit(job: DataJob, suffix: str, metadata: dict[str, str] | None = None) -> AuditLog:
    return AuditLog(
        tenant_id=job.tenant_id,
        action=f"data.{job.kind}.{suffix}",
        resource_type="data_job",
        resource_id=str(job.id),
        audit_metadata=metadata or {},
    )


def _event_page(db: Session, job: DataJob) -> list[Event]:
    query = select(Event).where(
        Event.tenant_id == job.tenant_id,
        Event.created_at <= job.scope_before,
    )
    if job.cursor_event_id is not None:
        query = query.where(Event.id > job.cursor_event_id)
    return db.scalars(query.order_by(Event.id.asc()).limit(JOB_BATCH_SIZE)).all()


def _attempt_record(attempt: DeliveryAttempt) -> dict[str, Any]:
    return {
        "id": str(attempt.id),
        "event_id": str(attempt.event_id),
        "attempt_number": attempt.attempt_number,
        "status": attempt.status,
        "started_at": attempt.started_at.isoformat(),
        "completed_at": attempt.completed_at.isoformat() if attempt.completed_at else None,
        "response_status": attempt.response_status,
        "duration_ms": attempt.duration_ms,
        "next_retry_at": attempt.next_retry_at.isoformat() if attempt.next_retry_at else None,
    }


def _write_export_page(db: Session, job: DataJob, events: list[Event]) -> tuple[int, int]:
    job_dir = export_directory() / str(job.id)
    job_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    chunk_path = job_dir / f"chunk-{job.page_number:08d}.ndjson"
    event_ids = [event.id for event in events]
    attempts = db.scalars(
        select(DeliveryAttempt)
        .where(DeliveryAttempt.event_id.in_(event_ids))
        .order_by(DeliveryAttempt.event_id.asc(), DeliveryAttempt.attempt_number.asc())
    ).all()
    attempts_by_event: dict[UUID, list[DeliveryAttempt]] = {}
    for attempt in attempts:
        attempts_by_event.setdefault(attempt.event_id, []).append(attempt)
    lineage = db.scalars(
        select(AuditLog).where(
            AuditLog.tenant_id == job.tenant_id,
            AuditLog.action == "event.replayed",
            AuditLog.resource_id.in_([str(event_id) for event_id in event_ids]),
        )
    ).all()
    with chunk_path.open("w", encoding="utf-8", newline="\n") as output:
        for event in events:
            output.write(
                json.dumps(
                    {
                        "record_type": "event",
                        "id": str(event.id),
                        "event_type": event.event_type,
                        "payload": event.payload,
                        "status": event.status,
                        "attempts": event.attempts,
                        "created_at": event.created_at.isoformat(),
                        "delivered_at": event.delivered_at.isoformat() if event.delivered_at else None,
                        "request_id": event.request_id,
                        "tenant_id": str(event.tenant_id),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                + "\n"
            )
            for attempt in attempts_by_event.get(event.id, []):
                output.write(
                    json.dumps(
                        {"record_type": "attempt", **_attempt_record(attempt)},
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
        for record in sorted(lineage, key=lambda item: (item.resource_id, item.id)):
            output.write(
                json.dumps(
                    {
                        "record_type": "replay_lineage",
                        "original_event_id": record.resource_id,
                        "replayed_event_id": record.audit_metadata.get("replayed_event_id"),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n"
            )
    return len(events), len(attempts)


def _finalize_export(job: DataJob, now: datetime) -> None:
    root = export_directory()
    job_dir = root / str(job.id)
    final_path = root / f"{job.id}.ndjson"
    digest = hashlib.sha256()
    size = 0
    with final_path.open("wb") as output:
        header = (json.dumps({"record_type": "metadata", "format_version": EXPORT_FORMAT_VERSION}, sort_keys=True) + "\n").encode()
        output.write(header)
        digest.update(header)
        size += len(header)
        for chunk_path in sorted(job_dir.glob("chunk-*.ndjson")):
            with chunk_path.open("rb") as source:
                while chunk := source.read(64 * 1024):
                    output.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
    shutil.rmtree(job_dir, ignore_errors=True)
    job.artifact_path = str(final_path)
    job.artifact_sha256 = digest.hexdigest()
    job.artifact_bytes = size
    job.expires_at = now + EXPORT_TTL


def _process_batch(db: Session, job: DataJob, now: datetime) -> None:
    tenant = db.get(Tenant, job.tenant_id)
    if tenant is None:
        raise RuntimeError("tenant_missing")
    if job.kind == "delete" and tenant.legal_hold:
        raise RuntimeError("legal_hold")
    events = _event_page(db, job)
    if not events:
        if job.kind == "export":
            _finalize_export(job, now)
        elif not job.resources_processed:
            job.resources_processed = {
                "events": 0,
                "attempts": 0,
                "audit_records_retained": 0,
                "destinations": 0,
            }
        job.status = "completed"
        job.lease_until = None
        db.add(
            _job_audit(
                job,
                "completed",
                {
                    "event_count": str(job.resources_processed.get("events", 0)),
                    "attempt_count": str(job.resources_processed.get("attempts", 0)),
                },
            )
        )
        return

    if job.kind == "export":
        event_count, attempt_count = _write_export_page(db, job, events)
        job.resources_processed = {
            "events": job.resources_processed.get("events", 0) + event_count,
            "attempts": job.resources_processed.get("attempts", 0) + attempt_count,
        }
        job.page_number += 1
    else:
        event_ids = [event.id for event in events]
        retained_audit_count = db.scalar(
            select(func.count()).select_from(AuditLog).where(
                AuditLog.tenant_id == job.tenant_id,
                AuditLog.resource_id.in_([str(event_id) for event_id in event_ids]),
            )
        ) or 0
        attempt_count = db.scalar(
            select(func.count()).select_from(DeliveryAttempt).where(DeliveryAttempt.event_id.in_(event_ids))
        ) or 0
        event_count = len(event_ids)
        db.execute(delete(DeliveryAttempt).where(DeliveryAttempt.event_id.in_(event_ids)))
        db.execute(
            delete(Event).where(Event.tenant_id == job.tenant_id, Event.id.in_(event_ids))
        )
        job.resources_processed = {
            "events": job.resources_processed.get("events", 0) + event_count,
            "attempts": job.resources_processed.get("attempts", 0) + attempt_count,
            "audit_records_retained": job.resources_processed.get("audit_records_retained", 0) + retained_audit_count,
            "destinations": 0,
        }
    job.cursor_event_id = events[-1].id
    job.status = "pending"
    job.lease_until = None
    job.attempts = 0


def _record_failure(job_id: UUID, failure_code: str) -> None:
    now = datetime.now(timezone.utc)
    with SessionLocal() as db, db.begin():
        job = db.scalar(select(DataJob).where(DataJob.id == job_id).with_for_update())
        if job is None or job.status != "processing":
            return
        if job.attempts >= JOB_MAX_ATTEMPTS:
            job.status = "failed"
            job.failure_code = failure_code
            job.lease_until = None
            db.add(_job_audit(job, "failed", {"failure_code": failure_code}))
        else:
            job.status = "pending"
            job.lease_until = now + timedelta(seconds=min(60, 2 ** job.attempts))


def process_one_data_job() -> bool:
    """Run one bounded page of one job; safe for multiple workers and restarts."""
    now = datetime.now(timezone.utc)
    with SessionLocal() as db, db.begin():
        job = db.scalar(
            select(DataJob)
            .where(
                or_(
                    (DataJob.status == "pending") & (DataJob.lease_until.is_(None) | (DataJob.lease_until <= now)),
                    (DataJob.status == "processing") & (DataJob.lease_until <= now),
                )
            )
            .order_by(DataJob.created_at.asc(), DataJob.id.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if job is None:
            return False
        job.status = "processing"
        job.attempts += 1
        job.lease_until = now + timedelta(seconds=JOB_LEASE_SECONDS)
        job_id = job.id
    try:
        with SessionLocal() as db, db.begin():
            job = db.scalar(select(DataJob).where(DataJob.id == job_id).with_for_update())
            if job is None or job.status != "processing":
                return True
            _process_batch(db, job, datetime.now(timezone.utc))
    except Exception as exc:
        failure_code = "legal_hold" if str(exc) == "legal_hold" else "job_processing_error"
        _record_failure(job_id, failure_code)
    return True


def cleanup_expired_exports(now: datetime | None = None) -> int:
    current = now or datetime.now(timezone.utc)
    removed = 0
    with SessionLocal() as db, db.begin():
        jobs = db.scalars(
            select(DataJob).where(
                DataJob.kind == "export",
                DataJob.status.in_(("completed", "expired")),
                DataJob.expires_at.is_not(None),
                DataJob.expires_at <= current,
                DataJob.artifact_path.is_not(None),
            )
        ).all()
        root = export_directory()
        for job in jobs:
            artifact = Path(job.artifact_path or "").resolve()
            if artifact.is_relative_to(root):
                artifact.unlink(missing_ok=True)
                removed += 1
            job.status = "expired"
            job.artifact_path = None
    return removed
