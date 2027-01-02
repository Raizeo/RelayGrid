import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import select, update

from app.db.models import WorkerLease
from app.worker import main as worker
from app.worker.leader import MaintenanceLeader

START = datetime(2027, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def sessions(request):
    return request.getfixturevalue(request.param)


def sample_value(name, **labels):
    return REGISTRY.get_sample_value(name, labels)


def acquire(sessions, leader, after=0):
    with sessions() as db, db.begin():
        return leader.try_acquire_or_renew(db, now=START + timedelta(seconds=after))


def release(sessions, leader, after=0):
    with sessions() as db, db.begin():
        return leader.release(db, now=START + timedelta(seconds=after))


def lease(sessions):
    with sessions() as db:
        return db.scalars(select(WorkerLease)).one()


def is_leader_gauge():
    return sample_value("relaygrid_worker_is_leader", role="maintenance")


def events(caplog):
    return [
        (record.getMessage(), record.fencing_token)
        for record in caplog.records
        if record.getMessage().startswith("worker_leadership_") and hasattr(record, "fencing_token")
    ]


def test_first_worker_leads_and_others_wait(sessions):
    first, second = MaintenanceLeader(45), MaintenanceLeader(45)

    status = acquire(sessions, first)
    assert (status.is_leader, status.fencing_token) == (True, 1)
    assert status.expires_at == START + timedelta(seconds=45)

    denied = acquire(sessions, second, after=44)
    assert (denied.is_leader, denied.fencing_token) == (False, None)
    assert denied.expires_at == status.expires_at
    assert lease(sessions).owner_id == first.owner_id


def test_renewing_moves_the_end_and_keeps_the_term(sessions):
    leader = MaintenanceLeader(45)
    acquire(sessions, leader)
    acquired_at = lease(sessions).acquired_at

    status = acquire(sessions, leader, after=40)
    assert (status.is_leader, status.fencing_token) == (True, 1)
    assert status.expires_at == START + timedelta(seconds=85)
    assert lease(sessions).acquired_at == acquired_at


def test_another_worker_takes_over_after_a_crash(sessions):
    crashed, standby = MaintenanceLeader(45), MaintenanceLeader(45)
    acquire(sessions, crashed)

    assert not acquire(sessions, standby, after=44.9).is_leader
    status = acquire(sessions, standby, after=45)
    assert (status.is_leader, status.fencing_token) == (True, 2)
    assert not acquire(sessions, crashed, after=46).is_leader


def test_own_lease_that_ran_out_starts_a_new_term(sessions):
    leader = MaintenanceLeader(45)
    acquire(sessions, leader)
    assert acquire(sessions, leader, after=60).fencing_token == 2


def test_former_leader_cannot_release_the_new_lease(sessions):
    former, current = MaintenanceLeader(45), MaintenanceLeader(45)
    acquire(sessions, former)
    acquire(sessions, current, after=50)

    assert release(sessions, former, after=51) is False
    assert lease(sessions).owner_id == current.owner_id
    assert not acquire(sessions, former, after=52).is_leader


def test_release_hands_over_at_once_and_the_token_still_grows(sessions):
    first, second = MaintenanceLeader(45), MaintenanceLeader(45)
    acquire(sessions, first)

    assert release(sessions, first, after=5) is True
    assert release(sessions, first, after=5) is False
    status = acquire(sessions, second, after=5)
    assert (status.is_leader, status.fencing_token) == (True, 2)


def test_roles_do_not_affect_each_other(sessions):
    assert acquire(sessions, MaintenanceLeader(45)).is_leader
    assert acquire(sessions, MaintenanceLeader(45, name="other")).is_leader


def test_keep_reports_every_change(sqlite, caplog):
    lost = []
    leader = MaintenanceLeader(45, on_loss=lambda: lost.append(True))
    assert is_leader_gauge() == 0

    with caplog.at_level(logging.INFO, logger="relaygrid.worker"):
        assert leader.keep(sqlite, 0)
        assert is_leader_gauge() == 1

        with sqlite() as db, db.begin():
            db.execute(update(WorkerLease).values(owner_id=MaintenanceLeader(45).owner_id, fencing_token=2))
        leader._next_check = 0
        assert not leader.keep(sqlite, 0)

    assert is_leader_gauge() == 0
    assert lost == [True]
    assert events(caplog) == [("worker_leadership_acquired", 1), ("worker_leadership_lost", 1)]
    record = next(r for r in caplog.records if r.getMessage() == "worker_leadership_acquired")
    assert f'"owner_id": "{leader.owner_id}", "lease_name": "maintenance", "fencing_token": 1' in (
        worker.JsonFormatter().format(record)
    )


def test_keep_asks_the_database_only_when_due(sqlite):
    calls = []

    def counted():
        calls.append(True)
        return sqlite()

    leader, standby = MaintenanceLeader(45), MaintenanceLeader(45)
    for _ in range(5):
        assert leader.keep(counted, 0)
    assert len(calls) == 1
    for _ in range(5):
        assert not standby.keep(counted, 60)
    assert len(calls) == 2


def test_database_error_ends_leadership_only_with_the_lease(sqlite, caplog):
    def broken():
        raise RuntimeError("password=secret")

    leader = MaintenanceLeader(45)
    caplog.set_level(logging.INFO, logger="relaygrid.worker")
    assert not leader.keep(broken, 0)
    assert leader.keep(sqlite, 0)

    leader._next_check = 0
    assert leader.keep(broken, 0)
    leader._next_check = leader._valid_until = 0
    # A scrape already sees it before the next check.
    assert is_leader_gauge() == 0
    assert not leader.keep(broken, 0)
    assert events(caplog) == [("worker_leadership_acquired", 1), ("worker_leadership_lost", 1)]
    assert "secret" not in caplog.text


@pytest.mark.postgres
def test_only_one_of_five_racing_workers_wins(postgres):
    leaders = [MaintenanceLeader(45) for _ in range(5)]
    for term in (1, 2, 3):
        barrier = threading.Barrier(5)
        results = {}

        def race(leader):
            with postgres() as db, db.begin():
                barrier.wait(10)
                results[leader.owner_id] = leader.try_acquire_or_renew(db)

        threads = [threading.Thread(target=race, args=(leader,)) for leader in leaders]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)

        assert len(results) == 5
        winners = [status for status in results.values() if status.is_leader]
        assert [status.fencing_token for status in winners] == [term]
        with postgres() as db, db.begin():
            assert sum(leader.release(db) for leader in leaders) == 1


@pytest.fixture
def worker_loops(monkeypatch):
    """Several `run_worker` loops in one process, and what each of them does."""
    done = {"claimed": set(), "cleaned": [], "refreshed": []}
    threads = []

    def note(kind):
        return threading.current_thread().name, done[kind]

    def claim(**_options):
        name, names = note("claimed")
        names.add(name)
        return []

    def clean():
        name, names = note("cleaned")
        names.append(name)
        return 0

    def refresh():
        name, names = note("refreshed")
        names.append(name)

    monkeypatch.setattr(worker, "start_worker_metrics_server", lambda: None)
    monkeypatch.setattr(worker, "start_worker_health_server", lambda: None)
    monkeypatch.setattr(worker, "claim_events", claim)
    monkeypatch.setattr(worker, "cleanup_terminal_events", clean)
    monkeypatch.setattr(worker, "refresh_queue_metrics", refresh)
    monkeypatch.setattr(worker, "EVENT_RETENTION_DAYS", 30)
    monkeypatch.setattr(worker, "EVENT_RETENTION_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(worker, "POLL_INTERVAL", 0.05)
    worker.stopping.clear()

    def start(*names):
        for name in names:
            threads.append(threading.Thread(target=worker.run_worker, name=name))
            threads[-1].start()

    def stop():
        worker.stopping.set()
        for thread in threads:
            thread.join(20)

    try:
        yield done, start, stop
    finally:
        stop()
        worker.stopping.clear()


def wait_until(condition):
    deadline = time.monotonic() + 15
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.mark.postgres
def test_only_the_leading_loop_does_maintenance(postgres, worker_loops):
    done, start, stop = worker_loops
    start("one", "two")
    wait_until(lambda: len(done["cleaned"]) >= 5 and done["claimed"] == {"one", "two"})

    with postgres() as db:
        row = db.scalars(select(WorkerLease)).one()
        assert row.fencing_token == 1
        assert row.expires_at > row.acquired_at
    # Before the stop, since a standby may lead for a moment once the leader has left.
    assert len(set(done["cleaned"])) == 1
    assert set(done["refreshed"]) == set(done["cleaned"])


@pytest.mark.postgres
def test_worker_takes_over_as_soon_as_the_leader_has_stopped(postgres, worker_loops):
    done, start, _stop = worker_loops
    leader = MaintenanceLeader(3600)
    assert leader.keep(postgres, 0)
    start("standby")
    wait_until(lambda: "standby" in done["claimed"])
    assert done["cleaned"] == []

    leader.step_down(postgres)
    wait_until(lambda: done["cleaned"])
    with postgres() as db:
        assert db.scalars(select(WorkerLease.fencing_token)).one() == 2


def test_worker_releases_its_lease_when_it_stops(sqlite, worker_loops, caplog):
    done, start, stop = worker_loops
    with caplog.at_level(logging.INFO, logger="relaygrid.worker"):
        start("only")
        wait_until(lambda: done["cleaned"])
        stop()

    assert events(caplog) == [("worker_leadership_acquired", 1), ("worker_leadership_released", 1)]
    assert is_leader_gauge() == 0
    assert acquire(sqlite, MaintenanceLeader(45), after=10**9).is_leader


def test_without_election_every_worker_does_maintenance(sqlite, worker_loops, monkeypatch):
    done, start, _stop = worker_loops
    monkeypatch.setattr(worker, "LEADER_ELECTION_ENABLED", False)
    start("one", "two")
    wait_until(lambda: set(done["cleaned"]) == {"one", "two"} == set(done["refreshed"]))
    assert is_leader_gauge() == 1
    with sqlite() as db:
        assert db.scalars(select(WorkerLease)).all() == []


def test_standby_does_not_keep_old_queue_numbers():
    worker.QUEUE_EVENTS.labels(status="pending").set(7)
    worker.QUEUE_OLDEST_DUE_AGE_SECONDS.labels(status="pending").set(7)
    worker.EXPIRED_LEASES_COUNT.set(7)
    worker.clear_queue_metrics()
    assert sample_value("relaygrid_queue_events", status="pending") == 0
    assert sample_value("relaygrid_queue_oldest_due_age_seconds", status="pending") == 0
    assert sample_value("relaygrid_expired_leases_count") == 0
