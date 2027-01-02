from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from threading import Event as Stop
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.db.models import Event
from app.db.wakeup import WorkerListener, notify_workers
from app.receiver.main import save_event
from app.worker.main import claim_events

pytestmark = pytest.mark.postgres


def listener(url):
    result = WorkerListener(url.render_as_string(hide_password=False))
    result.listen()
    assert result.connection is not None
    return result


def notice(worker, timeout=1):
    with closing(worker.connection.notifies(timeout=timeout)) as notices:
        return next(notices, None)


def test_notifications_follow_commit_and_rollback(postgres, postgres_url):
    with (
        closing(listener(postgres_url)) as first,
        closing(listener(postgres_url)) as second,
        postgres() as db,
    ):
        notify_workers(db)
        assert notice(first, 0.1) is None
        db.rollback()
        assert notice(first, 0.1) is None
        event = Event(id=uuid4(), event_type="test", payload={"private": "data"})
        save_event(db, event)
        for worker in (first, second):
            assert notice(worker).payload == ""
        replay = Event(id=uuid4(), event_type="test", payload=event.payload)
        save_event(db, replay, replay_of=event)
        assert notice(first).payload == ""


def test_disconnected_listener_falls_back_and_resubscribes(postgres, postgres_url):
    with closing(listener(postgres_url)) as worker, postgres() as db:
        pid = worker.connection.info.backend_pid
        db.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        worker.wait(Stop(), 1)
        assert worker.connection is None
        event = Event(id=uuid4(), event_type="test", payload={})
        save_event(db, event)
        worker.wait(Stop(), 0.1)
        assert [key for key, _ in claim_events()] == [event.id]
        worker.listen()
        notify_workers(db)
        db.commit()
        assert notice(worker).payload == ""


def test_notification_cannot_claim_delayed_event_early(postgres, postgres_url):
    now = datetime.now(timezone.utc)
    due = now + timedelta(minutes=1)
    with closing(listener(postgres_url)) as worker, postgres() as db:
        event = Event(
            id=uuid4(),
            event_type="test",
            payload={},
            status="retry_scheduled",
            next_attempt_at=due,
        )
        save_event(db, event)
        worker.wait(Stop(), 1)
        assert claim_events(now=now) == []
        assert [key for key, _ in claim_events(now=due)] == [event.id]


def test_committed_event_wakes_worker_before_fallback(postgres, postgres_url):
    stop = Stop()
    with (
        closing(listener(postgres_url)) as worker,
        postgres() as db,
        ThreadPoolExecutor(1) as pool,
    ):
        waiting = pool.submit(worker.wait, stop, 30)
        try:
            event = Event(id=uuid4(), event_type="test", payload={})
            save_event(db, event)
            waiting.result(timeout=3)
            assert [key for key, _ in claim_events()] == [event.id]
        finally:
            stop.set()
