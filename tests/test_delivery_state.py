"""Tests for centralized delivery state transitions, terminal_at backfill, and retention."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event as sa_event, select

from app.db.models import DeliveryAttempt, Event
from app.delivery.state import (
    ATTEMPT_STATUSES,
    ATTEMPT_TRANSITIONS,
    EVENT_STATUSES,
    EVENT_TRANSITIONS,
    InvalidStateTransitionError,
    transition_attempt,
    transition_event,
    validate_attempt_transition,
    validate_event_transition,
)
from app.worker import main as worker


@pytest.mark.parametrize("from_status", sorted(EVENT_STATUSES))
@pytest.mark.parametrize("to_status", sorted(EVENT_STATUSES))
def test_event_transition_matrix(from_status: str, to_status: str) -> None:
    expected_legal = to_status in EVENT_TRANSITIONS[from_status]
    if expected_legal:
        assert validate_event_transition(from_status, to_status) == to_status
    else:
        with pytest.raises(InvalidStateTransitionError) as exc_info:
            validate_event_transition(from_status, to_status)
        assert exc_info.value.entity == "event"
        assert exc_info.value.from_status == from_status
        assert exc_info.value.to_status == to_status


@pytest.mark.parametrize("from_status", sorted(ATTEMPT_STATUSES))
@pytest.mark.parametrize("to_status", sorted(ATTEMPT_STATUSES))
def test_attempt_transition_matrix(from_status: str, to_status: str) -> None:
    expected_legal = to_status in ATTEMPT_TRANSITIONS[from_status]
    if expected_legal:
        assert validate_attempt_transition(from_status, to_status) == to_status
    else:
        with pytest.raises(InvalidStateTransitionError) as exc_info:
            validate_attempt_transition(from_status, to_status)
        assert exc_info.value.entity == "delivery_attempt"
        assert exc_info.value.from_status == from_status
        assert exc_info.value.to_status == to_status


def test_unknown_statuses_and_missing_terminal_at_are_rejected() -> None:
    with pytest.raises(InvalidStateTransitionError):
        validate_event_transition("unknown", "processing")
    with pytest.raises(InvalidStateTransitionError):
        validate_event_transition("pending", "unknown")
    with pytest.raises(InvalidStateTransitionError):
        validate_attempt_transition("unknown", "failed")
    with pytest.raises(InvalidStateTransitionError):
        validate_attempt_transition("processing", "unknown")

    event = SimpleNamespace(status="processing", terminal_at=None)
    with pytest.raises(ValueError, match="terminal_at is required"):
        transition_event(event, "delivered")
    assert event.status == "processing"
    assert event.terminal_at is None

    now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    assert transition_event(event, "failed", terminal_at=now) == "failed"
    assert event.status == "failed"
    assert event.terminal_at == now

    attempt = SimpleNamespace(status="processing")
    assert transition_attempt(attempt, "interrupted") == "interrupted"
    assert attempt.status == "interrupted"


def _make_mock_client(status_code: int) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(status_code))
    )


def test_worker_sets_terminal_at_on_delivered_failed_and_lease_exhaustion(
    sqlite, monkeypatch
) -> None:
    session_factory = sqlite
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 2)
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 30)

    t0 = datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc)
    with session_factory() as db, db.begin():
        delivered_evt = Event(event_type="ok", payload={"n": 1}, status="pending", created_at=t0)
        failed_evt = Event(event_type="bad", payload={"n": 2}, status="pending", created_at=t0)
        exhausted_evt = Event(
            event_type="stale",
            payload={"n": 3},
            status="processing",
            attempts=2,
            processing_started_at=t0 - timedelta(minutes=5),
            created_at=t0 - timedelta(minutes=10),
        )
        db.add_all([delivered_evt, failed_evt, exhausted_evt])
        db.flush()
        db.add(
            DeliveryAttempt(
                event_id=exhausted_evt.id,
                attempt_number=2,
                status="processing",
                started_at=t0 - timedelta(minutes=5),
            )
        )
        delivered_id = delivered_evt.id
        failed_id = failed_evt.id
        exhausted_id = exhausted_evt.id

    claimed = dict(worker.claim_events(now=t0, batch_size=10))
    assert exhausted_id not in claimed
    assert delivered_id in claimed
    assert failed_id in claimed

    with _make_mock_client(200) as ok_client:
        worker.deliver_event(delivered_id, claimed[delivered_id], ok_client)
    with _make_mock_client(400) as bad_client:
        worker.deliver_event(failed_id, claimed[failed_id], bad_client)

    with session_factory() as db:
        for event_id, expected_status in (
            (delivered_id, "delivered"),
            (failed_id, "failed"),
            (exhausted_id, "failed"),
        ):
            row = db.get(Event, event_id)
            assert row is not None
            assert row.status == expected_status
            assert row.terminal_at is not None
        assert worker.aware_utc(db.get(Event, exhausted_id).terminal_at) == t0


def test_backfill_terminal_at_bounded_batches_and_sources(sqlite, monkeypatch) -> None:
    session_factory = sqlite
    monkeypatch.setattr(worker, "SessionLocal", session_factory)

    base = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
    delivered_at = base + timedelta(hours=3)
    attempt_completed_at = base + timedelta(hours=5)

    with session_factory() as db, db.begin():
        e_delivered = Event(
            event_type="delivered.legacy",
            payload={},
            status="delivered",
            created_at=base,
            delivered_at=delivered_at,
            terminal_at=None,
        )
        e_failed_attempt = Event(
            event_type="failed.attempt",
            payload={},
            status="failed",
            created_at=base + timedelta(minutes=1),
            terminal_at=None,
        )
        e_failed_no_attempt = Event(
            event_type="failed.legacy",
            payload={},
            status="failed",
            created_at=base + timedelta(minutes=2),
            terminal_at=None,
        )
        e_pending = Event(
            event_type="pending",
            payload={},
            status="pending",
            created_at=base,
            terminal_at=None,
        )
        db.add_all([e_delivered, e_failed_attempt, e_failed_no_attempt, e_pending])
        db.flush()
        db.add(
            DeliveryAttempt(
                event_id=e_failed_attempt.id,
                attempt_number=1,
                status="failed",
                started_at=base + timedelta(hours=4),
                completed_at=attempt_completed_at,
            )
        )
        ids = (e_delivered.id, e_failed_attempt.id, e_failed_no_attempt.id, e_pending.id)

    assert worker.backfill_terminal_at(batch_size=2, max_batches=1) == 2
    assert worker.backfill_terminal_at(batch_size=2) == 1
    assert worker.backfill_terminal_at(batch_size=2) == 0

    with session_factory() as db:
        assert worker.aware_utc(db.get(Event, ids[0]).terminal_at) == delivered_at
        assert worker.aware_utc(db.get(Event, ids[1]).terminal_at) == attempt_completed_at
        assert worker.aware_utc(db.get(Event, ids[2]).terminal_at) == base + timedelta(minutes=2)
        assert db.get(Event, ids[3]).terminal_at is None


def test_cleanup_uses_indexed_terminal_at_path_and_legacy_fallback(
    sqlite, monkeypatch
) -> None:
    session_factory = sqlite
    engine = session_factory.kw["bind"]
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "EVENT_RETENTION_DAYS", 7)

    now = datetime(2027, 1, 20, 0, 0, tzinfo=timezone.utc)
    old = now - timedelta(days=10)
    fresh = now - timedelta(days=2)

    with session_factory() as db, db.begin():
        e_indexed_old = Event(
            event_type="idx.old",
            payload={},
            status="delivered",
            created_at=old,
            delivered_at=old,
            terminal_at=old,
        )
        e_indexed_fresh = Event(
            event_type="idx.fresh",
            payload={},
            status="failed",
            created_at=old,
            terminal_at=fresh,
        )
        e_legacy_old = Event(
            event_type="legacy.old",
            payload={},
            status="failed",
            created_at=old,
            terminal_at=None,
        )
        db.add_all([e_indexed_old, e_indexed_fresh, e_legacy_old])
        db.flush()
        old_id, fresh_id, legacy_id = e_indexed_old.id, e_indexed_fresh.id, e_legacy_old.id

    statements: list[str] = []

    def capture(_conn, _cursor, statement, _params, _ctx, _executemany):
        statements.append(statement)

    sa_event.listen(engine, "before_cursor_execute", capture)
    try:
        # Batch size 1 hits ONLY the indexed terminal_at fast path (no correlated subquery).
        assert worker.cleanup_terminal_events(now=now, batch_size=1) == 1
    finally:
        sa_event.remove(engine, "before_cursor_execute", capture)

    select_stmts = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(select_stmts) == 1
    assert "terminal_at IS NOT NULL" in select_stmts[0]
    assert "delivery_attempts" not in select_stmts[0].lower()

    # Next batch drains the legacy terminal_at IS NULL row safely while keeping fresh row.
    assert worker.cleanup_terminal_events(now=now, batch_size=10) == 1

    with session_factory() as db:
        remaining = list(db.scalars(select(Event.id)).all())
        assert remaining == [fresh_id]
        assert old_id not in remaining
        assert legacy_id not in remaining
