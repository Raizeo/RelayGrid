"""What the operator commands read from, and change in, the queue."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import column, func, inspect, or_, select, table
from sqlalchemy.orm import Session, load_only

from app.db.models import DeliveryAttempt, Event
from app.delivery.errors import DeliveryErrorCode
from app.delivery.state import transition_attempt, transition_event
from app.worker import main as worker

EVENT_STATUSES = ("pending", "processing", "retry_scheduled", "delivered", "failed")
EVENT_COLUMNS = (
    Event.event_type,
    Event.status,
    Event.attempts,
    Event.processing_started_at,
    Event.next_attempt_at,
    Event.last_error,
    Event.error_code,
    Event.terminal_at,
)
TOP_ERROR_CODES = 10
MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"

Report = dict[str, Any]


def _seconds(later: datetime, earlier: datetime) -> float:
    return round(max(0.0, (later - earlier).total_seconds()), 3)


def _expired(now: datetime):
    """The same condition that lets a worker claim an event from another one."""
    cutoff = now - timedelta(seconds=worker.PROCESSING_LEASE)
    return (Event.status == "processing") & (Event.processing_started_at <= cutoff)


def _count_expired(db: Session, now: datetime) -> int:
    return db.scalar(select(func.count()).select_from(Event).where(_expired(now))) or 0


def _migrations(db: Session) -> Report | None:
    """Which migrations ran, and which are still missing. None without a record of them."""
    if not inspect(db.connection()).has_table("schema_migrations"):
        return None
    applied = set(db.scalars(select(column("version")).select_from(table("schema_migrations"))))
    available = {path.name for path in MIGRATIONS.glob("*.sql")}
    return {"latest": max(applied, default=None), "pending": sorted(available - applied)}


def queue_summary(db: Session, now: datetime, window: timedelta) -> Report:
    counts = dict(db.execute(select(Event.status, func.count()).group_by(Event.status)).all())
    due, oldest = db.execute(
        select(func.count(), func.min(Event.created_at)).where(
            Event.status.in_(("pending", "retry_scheduled")),
            or_(Event.next_attempt_at.is_(None), Event.next_attempt_at <= now),
        )
    ).one()
    failures = func.count().label("failures")
    codes = db.execute(
        select(DeliveryAttempt.error_code, failures)
        .where(DeliveryAttempt.error_code.is_not(None), DeliveryAttempt.completed_at >= now - window)
        .group_by(DeliveryAttempt.error_code)
        .order_by(failures.desc(), DeliveryAttempt.error_code)
        .limit(TOP_ERROR_CODES)
    ).all()
    return {
        "checked_at": now.isoformat(),
        "events": {status: counts.get(status, 0) for status in EVENT_STATUSES},
        "due": due,
        "oldest_due_age_seconds": _seconds(now, worker.aware_utc(oldest)) if oldest else None,
        "expired_leases": _count_expired(db, now),
        "error_window_hours": window.total_seconds() / 3600,
        "error_codes": [{"error_code": code, "attempts": number} for code, number in codes],
        "migrations": _migrations(db),
    }


def _find_expired(db: Session, now: datetime, limit: int, *, lock: bool = False) -> list[Any]:
    """The longest expired first. Payloads can be large and are not needed, so they stay there."""
    query = (
        select(Event)
        .options(load_only(*EVENT_COLUMNS, raiseload=True))
        .where(_expired(now))
        .order_by(Event.processing_started_at, Event.id)
        .limit(limit)
    )
    return list(db.scalars(query.with_for_update(skip_locked=True) if lock else query))


def _describe(event: Any, now: datetime) -> Report:
    started_at = worker.aware_utc(event.processing_started_at)
    return {
        "event_id": str(event.id),
        "event_type": event.event_type,
        "attempts": event.attempts,
        "processing_started_at": started_at.isoformat(),
        "expired_for_seconds": _seconds(now, started_at + timedelta(seconds=worker.PROCESSING_LEASE)),
    }


def expired_leases(db: Session, now: datetime, limit: int) -> Report:
    return {
        "checked_at": now.isoformat(),
        "lease_seconds": worker.PROCESSING_LEASE,
        "expired_leases": _count_expired(db, now),
        "events": [_describe(event, now) for event in _find_expired(db, now, limit)],
    }


def _release(db: Session, event: Any, now: datetime) -> None:
    """What claim_events() does with an expired event, up to the new attempt it starts."""
    attempts = db.scalars(
        select(DeliveryAttempt).where(
            DeliveryAttempt.event_id == event.id, DeliveryAttempt.status == "processing"
        )
    )
    for attempt in attempts:
        started_at = worker.aware_utc(attempt.started_at)
        transition_attempt(attempt, "interrupted")
        attempt.error = "Worker lease expired before attempt completed"
        attempt.error_code = DeliveryErrorCode.LEASE_EXPIRED
        attempt.completed_at = max(now, started_at)
        attempt.duration_ms = max(0, int((now - started_at).total_seconds() * 1000))

    event.processing_started_at = None
    if event.attempts >= worker.MAX_ATTEMPTS:
        transition_event(event, "failed", terminal_at=now)
        event.last_error = (
            event.last_error or "Maximum delivery attempts exhausted after worker interruption"
        )
        event.error_code = DeliveryErrorCode.MAX_ATTEMPTS_EXHAUSTED
        event.next_attempt_at = None
    else:
        transition_event(event, "retry_scheduled")
        event.error_code = DeliveryErrorCode.LEASE_EXPIRED
        event.next_attempt_at = now


def release_expired_leases(db: Session, now: datetime, limit: int, *, apply: bool) -> Report:
    total = _count_expired(db, now)
    rows = []
    for event in _find_expired(db, now, limit, lock=apply):
        new_status = "failed" if event.attempts >= worker.MAX_ATTEMPTS else "retry_scheduled"
        rows.append({**_describe(event, now), "new_status": new_status})
        if apply:
            _release(db, event, now)
    return {
        "checked_at": now.isoformat(),
        "applied": apply,
        "expired_leases": total,
        "selected": len(rows),
        "events": rows,
    }
