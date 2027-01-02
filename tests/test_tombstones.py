from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event as Signal

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import IntegrityError

from app.db.models import Event, IdempotencyTombstone
from app.worker import main as worker

HEADERS = {"Idempotency-Key": "retry-42"}
BODY = {"event_type": "example.created", "payload": {"value": 1, "private": "hidden"}}


def terminal(database, key="retry-42"):
    with database.begin() as db:
        row = Event(
            **BODY,
            status="failed",
            idempotency_key=key,
            created_at=datetime.now(timezone.utc) - timedelta(days=45),
        )
        db.add(row)
        db.flush()
        return row.id


def test_archived_retries_never_queue_or_expose_payload(client, database):
    original = terminal(database)
    assert worker.cleanup_terminal_events() == 1
    with database() as db:
        item = db.get(IdempotencyTombstone, "retry-42")
        assert item.event_id == original
        assert len(item.request_fingerprint) == 64
        assert "hidden" not in str(vars(item))
    for body, match in [
        (BODY, True),
        (dict(BODY, payload={"private": "hidden", "value": 1.0}), True),
        (dict(BODY, payload={"private": "hidden", "value": True}), False),
        (dict(BODY, event_type="different"), False),
        (dict(BODY, schema_id="different"), False),
    ]:
        response = client.post("/v1/events", headers=HEADERS, json=body)
        assert response.status_code == 409
        assert ("Original event expired" in response.text) is match
        assert "hidden" not in response.text
    with database() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == 0


def test_archive_failure_rolls_back_whole_batch(database):
    terminal(database)
    worker.cleanup_terminal_events()
    # Simulate an inconsistent existing key to trigger a real primary key violation.
    original = terminal(database)
    other = terminal(database, "other")
    with pytest.raises(IntegrityError):
        worker.cleanup_terminal_events()
    with database() as db:
        assert db.get(Event, original) and db.get(Event, other)
        assert db.get(IdempotencyTombstone, "other") is None


def test_prune_is_bounded_and_keys_expire_at_deadline(database, client, monkeypatch):
    monkeypatch.setattr(worker, "IDEMPOTENCY_TOMBSTONE_RETENTION_DAYS", 1)
    now = datetime.now(timezone.utc)
    for key in ["first", "retry-42", "last"]:
        terminal(database, key)
    assert worker.cleanup_terminal_events(now=now - timedelta(days=1)) == 3
    assert worker.cleanup_terminal_events(now=now, batch_size=1) == 0
    with database() as db:
        assert db.scalar(select(func.count()).select_from(IdempotencyTombstone)) == 2
        assert db.get(IdempotencyTombstone, "retry-42")
    assert client.post("/v1/events", headers=HEADERS, json=BODY).status_code == 202
    with database() as db:
        assert db.get(IdempotencyTombstone, "retry-42") is None


@pytest.mark.postgres
def test_postgres_retry_during_retention(postgres):
    from fastapi import Response, HTTPException
    from starlette.requests import Request
    from app.receiver import main as receiver

    original = terminal(postgres)
    deleting, release = Signal(), Signal()
    engine = postgres.kw["bind"]

    def before_commit(conn, cursor, sql, params, context, many):
        if sql.startswith("DELETE FROM events "):
            deleting.set()
            assert release.wait(5)

    def retry():
        with postgres() as db:
            return receiver.create_event(
                receiver.EventCreate(**BODY),
                Request({"type": "http", "headers": []}),
                Response(),
                "retry-42",
                db,
                None,
            )

    event.listen(engine, "after_cursor_execute", before_commit)
    with ThreadPoolExecutor(max_workers=1) as pool:
        cleanup = pool.submit(worker.cleanup_terminal_events)
        try:
            assert deleting.wait(5)
            assert retry().id == original
        finally:
            release.set()
        assert cleanup.result(timeout=5) == 1
    event.remove(engine, "after_cursor_execute", before_commit)
    with pytest.raises(HTTPException) as exc:
        retry()
    assert exc.value.status_code == 409
    with postgres() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == 0


@pytest.mark.postgres
def test_prune_skips_locked_reservations(postgres, monkeypatch):
    monkeypatch.setattr(worker, "IDEMPOTENCY_TOMBSTONE_RETENTION_DAYS", 1)
    now = datetime.now(timezone.utc)
    terminal(postgres, "a")
    terminal(postgres, "b")
    assert worker.cleanup_terminal_events(now=now - timedelta(days=1)) == 2
    with postgres.begin() as locker:
        locker.get(IdempotencyTombstone, "a", with_for_update=True)
        assert worker.cleanup_terminal_events(now=now, batch_size=1) == 0
        with postgres() as db:
            assert db.get(IdempotencyTombstone, "a") is not None
            assert db.get(IdempotencyTombstone, "b") is None
