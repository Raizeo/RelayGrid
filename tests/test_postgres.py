"""What SQLite cannot show: the migration, and two workers or requests at the same time."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import http.server
from pathlib import Path
import threading
from threading import Barrier, Event as Signal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException, Response
from sqlalchemy import create_engine, event, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from app.db.database import Base
from app.db.models import (
    AuditLog,
    DeliveryAttempt,
    Event,
    EventSchemaActivation,
    EventSchemaVersion,
)
from app.db.verify_audit_log import GENESIS_HASH, verify_audit_log_chain
from app.receiver import main as receiver
from app.receiver import schema_api
from app.worker import main as worker

pytestmark = pytest.mark.postgres

MIGRATIONS = [
    "0001_durable_delivery.sql",
    "0002_trace_context.sql",
    "0005_replay_idempotency.sql",
]

# The table from before attempts, leases and idempotency keys existed.
ORIGINAL_EVENTS = """
CREATE TABLE events (
    id uuid PRIMARY KEY,
    event_type varchar(255) NOT NULL,
    payload jsonb NOT NULL,
    status varchar(30) NOT NULL DEFAULT 'pending',
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz,
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    delivered_at timestamptz
)
"""


def add_events(factory, count, **values):
    with factory() as db:
        events = [Event(event_type="test.event", payload={"n": n}, **values) for n in range(count)]
        db.add_all(events)
        db.commit()
        return {event.id for event in events}


def columns(engine, table):
    """Name, type and nullability of every column, as PostgreSQL has them."""
    return {
        column["name"]: (column["type"].compile(engine.dialect), column["nullable"])
        for column in inspect(engine).get_columns(table)
    }


def migration_versions():
    migration_dir = Path(__file__).resolve().parents[1] / "migrations"
    return sorted(path.name for path in migration_dir.glob("*.sql"))


def test_migrated_tables_match_the_models(postgres):
    engine = postgres.kw["bind"]
    for table in Base.metadata.sorted_tables:
        expected = {
            column.name: (column.type.compile(engine.dialect), column.nullable)
            for column in table.columns
        }
        assert columns(engine, table.name) == expected


def test_audit_log_indexes_and_immutability(postgres):
    engine = postgres.kw["bind"]
    indexes = {index["name"] for index in inspect(engine).get_indexes("audit_logs")}
    assert indexes == {
        "ix_audit_logs_occurred_at_id",
        "ix_audit_logs_resource",
        "uq_audit_logs_seq",
    }

    with postgres() as db:
        original_id = uuid4()
        replayed_id = uuid4()
        record = AuditLog(
            action="event.replayed",
            resource_type="event",
            resource_id=str(original_id),
            request_id="audit-pg-test",
            audit_metadata={
                "original_event_id": str(original_id),
                "replayed_event_id": str(replayed_id),
            },
        )
        db.add(record)
        db.commit()
        record_id = record.id

    with pytest.raises(IntegrityError, match="audit_logs is append-only"):
        with engine.begin() as connection:
            connection.execute(
                text("UPDATE audit_logs SET resource_id = 'changed' WHERE id = :id"),
                {"id": record_id},
            )

    with pytest.raises(IntegrityError, match="audit_logs is append-only"):
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM audit_logs WHERE id = :id"),
                {"id": record_id},
            )

    with pytest.raises(IntegrityError, match="audit_logs is append-only"):
        with engine.begin() as connection:
            connection.execute(text("TRUNCATE TABLE audit_logs"))

    with engine.connect() as connection:
        stored = connection.execute(
            text("SELECT resource_id FROM audit_logs WHERE id = :id"),
            {"id": record_id},
        ).scalar_one()
    assert stored == str(original_id)

    with pytest.raises(IntegrityError):
        with postgres() as db:
            db.add(
                AuditLog(
                    action="event.replayed",
                    resource_type="event",
                    resource_id=str(uuid4()),
                    audit_metadata={"payload": "must-not-be-stored"},
                )
            )
            db.commit()


def test_migration_can_run_again(postgres, migrate):
    engine = postgres.kw["bind"]
    before = {table: columns(engine, table) for table in inspect(engine).get_table_names()}
    indexes = {table: inspect(engine).get_indexes(table) for table in before}
    ids = add_events(postgres, 2)

    applied = migrate()

    assert applied == []
    assert {table: columns(engine, table) for table in inspect(engine).get_table_names()} == before
    assert {table: inspect(engine).get_indexes(table) for table in before} == indexes
    with postgres() as db:
        assert set(db.scalars(select(Event.id))) == ids
        versions = db.execute(text("SELECT version FROM schema_migrations ORDER BY version")).scalars().all()

        
        assert versions == migration_versions()


def test_migration_runs_non_idempotent_file_only_once(postgres, migrate, tmp_path):
    first = tmp_path / "0001_durable_delivery.sql"
    second = tmp_path / "0002_trace_context.sql"
    third = tmp_path / "0003_non_idempotent.sql"
    first.write_text("-- baseline already applied", encoding="utf-8")
    second.write_text("-- baseline already applied", encoding="utf-8")
    third.write_text("CREATE TABLE migration_once_probe (id integer PRIMARY KEY);", encoding="utf-8")

    assert migrate(migration_dir=tmp_path) == ["0003_non_idempotent.sql"]
    assert migrate(migration_dir=tmp_path) == []


def test_error_code_migration_preserves_legacy_events_and_attempts(postgres_url, migrate, tmp_path):
    from pathlib import Path
    from shutil import copyfile

    repository_migrations = Path(__file__).resolve().parents[1] / "migrations"
    baseline_dir = tmp_path / "baseline"
    baseline_dir.mkdir()
    for name in ("0001_durable_delivery.sql", "0002_trace_context.sql"):
        copyfile(repository_migrations / name, baseline_dir / name)
    assert migrate(migration_dir=baseline_dir) == [
        "0001_durable_delivery.sql",
        "0002_trace_context.sql",
    ]

    event_id, attempt_id = uuid4(), uuid4()
    engine = create_engine(postgres_url)
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO events (id, event_type, payload) VALUES (:id, 'legacy', '{\"n\": 1}')"),
            {"id": event_id},
        )
        connection.execute(
            text(
                "INSERT INTO delivery_attempts (id, event_id, attempt_number, status, started_at) "
                "VALUES (:id, :event_id, 1, 'failed', now())"
            ),
            {"id": attempt_id, "event_id": event_id},
        )

    error_code_dir = tmp_path / "error-code"
    error_code_dir.mkdir()
    copyfile(
        repository_migrations / "0003_delivery_error_codes.sql",
        error_code_dir / "0003_delivery_error_codes.sql",
    )
    assert migrate(migration_dir=error_code_dir) == ["0003_delivery_error_codes.sql"]
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT error_code FROM events WHERE id = :id"), {"id": event_id}
        ).scalar_one() is None
        assert connection.execute(
            text("SELECT error_code FROM delivery_attempts WHERE id = :id"), {"id": attempt_id}
        ).scalar_one() is None
    engine.dispose()


def test_migration_adopts_existing_schema_and_applies_pending_migration(postgres_url, migrate):
    # First install schema normally, then simulate a pre-tracking database by dropping schema_migrations.
    migrate()
    engine = create_engine(postgres_url)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE schema_migrations"))
        conn.execute(
            text("INSERT INTO events (id, event_type, payload, status) VALUES (:id, 'keep.me', '{\"ok\": true}', 'pending')"),
            {"id": uuid4()},
        )

    assert migrate() == []
    with engine.connect() as conn:
        versions = conn.execute(text("SELECT version FROM schema_migrations ORDER BY version")).scalars().all()
        assert versions == migration_versions()
        assert conn.execute(text("SELECT count(*) FROM events WHERE event_type = 'keep.me'")).scalar_one() == 1
        assert conn.execute(text("SELECT error_code FROM events WHERE event_type = 'keep.me'")).scalar_one() is None
    engine.dispose()


def test_failed_migration_rolls_back_and_is_not_recorded(postgres, migrate, tmp_path):
    (tmp_path / "0001_durable_delivery.sql").write_text("-- baseline", encoding="utf-8")
    (tmp_path / "0002_trace_context.sql").write_text("-- baseline", encoding="utf-8")
    (tmp_path / "0003_broken.sql").write_text(
        "CREATE TABLE should_roll_back (id integer PRIMARY KEY); SELECT 1 / 0;",
        encoding="utf-8",
    )

    with pytest.raises(Exception):
        migrate(migration_dir=tmp_path)

    engine = postgres.kw["bind"]
    assert "should_roll_back" not in inspect(engine).get_table_names()
    with engine.connect() as conn:
        versions = conn.execute(text("SELECT version FROM schema_migrations ORDER BY version")).scalars().all()
        assert versions == migration_versions()


def test_concurrent_migration_runners_serialize_cleanly(postgres_url, migrate, tmp_path):
    migrate()
    (tmp_path / "0001_durable_delivery.sql").write_text("-- baseline", encoding="utf-8")
    (tmp_path / "0002_trace_context.sql").write_text("-- baseline", encoding="utf-8")
    (tmp_path / "0003_concurrent.sql").write_text(
        "CREATE TABLE concurrent_migration_probe (id integer PRIMARY KEY);",
        encoding="utf-8",
    )
    start = Barrier(3)

    def run(_):
        start.wait(10)
        return migrate(migration_dir=tmp_path)

    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(run, range(3)))

    assert sorted(len(r) for r in results) == [0, 0, 1]
    assert [r for r in results if r] == [["0003_concurrent.sql"]]


def test_migration_keeps_events_of_the_original_table(postgres_url, migrate, monkeypatch):
    waiting, stuck = uuid4(), uuid4()
    engine = create_engine(postgres_url)
    with engine.begin() as connection:
        connection.execute(text(ORIGINAL_EVENTS))
        for event_id, status in ((waiting, "pending"), (stuck, "processing")):
            connection.execute(
                text("INSERT INTO events (id, event_type, payload, status) VALUES (:id, 'old', '{\"n\": 1}', :status)"),
                {"id": event_id, "status": status},
            )

    migrate()

    monkeypatch.setattr(worker, "SessionLocal", sessionmaker(bind=engine))
    assert {event_id for event_id, _ in worker.claim_events()} == {waiting, stuck}
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT error_code FROM events WHERE id = :event_id"), {"event_id": waiting}
        ).scalar_one() is None
    engine.dispose()


def test_a_worker_skips_events_that_another_one_is_claiming(postgres):
    """The first worker stops right before its commit, while the second one claims."""
    ids = add_events(postgres, 3)
    claimed, finished = Signal(), Signal()

    def stop_before_commit(_session):
        if not claimed.is_set():
            claimed.set()
            assert finished.wait(10)

    event.listen(postgres, "before_commit", stop_before_commit)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(worker.claim_events, batch_size=2)
        assert claimed.wait(10)
        try:
            second = worker.claim_events(batch_size=3)
        finally:
            finished.set()
        first = first.result(10)

    assert (len(first), len(second)) == (2, 1)
    assert {event_id for event_id, _ in first + second} == ids


def test_many_workers_claim_every_event_once(postgres):
    ids = add_events(postgres, 60)
    start = Barrier(6)

    def work(_):
        start.wait(10)
        claims = []
        while batch := worker.claim_events(batch_size=3):
            claims += batch
        return claims

    with ThreadPoolExecutor(6) as pool:
        claims = [claim for batch in pool.map(work, range(6)) for claim in batch]

    assert len(claims) == 60
    assert {event_id for event_id, _ in claims} == ids
    with postgres() as db:
        assert set(db.scalars(select(Event.attempts))) == {1}
        assert db.scalar(select(func.count()).select_from(DeliveryAttempt)) == 60


def test_an_expired_lease_is_taken_over_once(postgres, monkeypatch):
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 5)
    long_ago = datetime.now(timezone.utc) - timedelta(seconds=10)
    (event_id,) = add_events(postgres, 1, status="processing", attempts=1, processing_started_at=long_ago)
    with postgres() as db:
        db.add(DeliveryAttempt(event_id=event_id, attempt_number=1, started_at=long_ago))
        db.commit()
    start = Barrier(4)

    def work(_):
        start.wait(10)
        return worker.claim_events()

    with ThreadPoolExecutor(4) as pool:
        claims = [claim for batch in pool.map(work, range(4)) for claim in batch]

    assert [claimed for claimed, _ in claims] == [event_id]
    with postgres() as db:
        attempts = db.scalars(select(DeliveryAttempt).order_by(DeliveryAttempt.attempt_number)).all()
        assert [(attempt.attempt_number, attempt.status) for attempt in attempts] == [(1, "interrupted"), (2, "processing")]


def test_two_requests_with_one_idempotency_key_store_one_event(postgres):
    """Neither of the two finds an event, because both look before the other one commits."""
    both_looked = Barrier(2)
    event.listen(postgres, "before_commit", lambda _session: both_looked.wait(10))
    body = receiver.EventCreate(event_type="order.created", payload={"id": "ord_1"})

    def post(_):
        response = Response(status_code=202)  # what the route sets, a duplicate changes it
        request = Request({"type": "http", "method": "POST", "path": "/v1/events", "headers": []})
        with postgres() as db:
            stored = receiver.create_event(body, request, response, idempotency_key="order-1", db=db, _=None)
        return stored.id, response.status_code

    with ThreadPoolExecutor(2) as pool:
        (first, first_code), (second, second_code) = pool.map(post, range(2))

    assert first == second
    assert sorted((first_code, second_code)) == [200, 202]
    with postgres() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == 1


def test_ready_returns_503_when_delivery_attempts_table_missing(postgres, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.delenv("RELAYGRID_API_KEY", raising=False)
    monkeypatch.setenv("RELAYGRID_AUTH_DISABLED", "true")
    engine = postgres.kw["bind"]
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE delivery_attempts"))

    def get_test_db():
        with postgres() as db:
            yield db

    receiver.app.dependency_overrides[receiver.get_db] = get_test_db
    try:
        with TestClient(receiver.app) as client:
            assert client.get("/ready").status_code == 503
    finally:
        receiver.app.dependency_overrides.pop(receiver.get_db, None)


def test_postgres_engine_applies_configured_timeouts(postgres_url, monkeypatch):
    from app.db.database import build_engine_connect_args

    monkeypatch.setenv("DB_CONNECT_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("DB_STATEMENT_TIMEOUT_MS", "12000")
    monkeypatch.setenv("DB_LOCK_TIMEOUT_MS", "2000")

    args = build_engine_connect_args(postgres_url.render_as_string(hide_password=False))
    engine = create_engine(postgres_url, connect_args=args)
    try:
        with engine.connect() as conn:
            assert conn.execute(text("SHOW statement_timeout")).scalar_one() == "12s"
            assert conn.execute(text("SHOW lock_timeout")).scalar_one() == "2s"
    finally:
        engine.dispose()


def test_concurrent_same_idempotency_key_with_conflicting_payloads_returns_409(postgres):
    both_looked = Barrier(2)
    event.listen(postgres, "before_commit", lambda _session: both_looked.wait(10))
    bodies = [
        receiver.EventCreate(event_type="order.created", payload={"id": "ord_1"}),
        receiver.EventCreate(event_type="order.created", payload={"id": "ord_2"}),
    ]

    def post(body):
        response = Response(status_code=202)
        request = Request({"type": "http", "method": "POST", "path": "/v1/events", "headers": []})
        with postgres() as db:
            try:
                receiver.create_event(body, request, response, idempotency_key="conflict-race", db=db, _=None)
                return response.status_code
            except HTTPException as exc:
                return exc.status_code

    with ThreadPoolExecutor(2) as pool:
        codes = list(pool.map(post, bodies))

    assert sorted(codes) == [202, 409]
    with postgres() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == 1


def test_retention_cleanup_deletes_no_more_than_configured_batch(postgres, monkeypatch):
    monkeypatch.setattr(worker, "EVENT_RETENTION_DAYS", 30)
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=31)
    add_events(postgres, 5, status="delivered", created_at=now, delivered_at=old)

    assert worker.cleanup_terminal_events(now=now, batch_size=2) == 2
    with postgres() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == 3


def test_concurrent_retention_workers_delete_each_terminal_event_once(postgres, monkeypatch):
    monkeypatch.setattr(worker, "EVENT_RETENTION_DAYS", 30)
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=31)
    ids = add_events(postgres, 60, status="delivered", created_at=now, delivered_at=old)
    with postgres() as db:
        db.add_all(
            [
                DeliveryAttempt(
                    event_id=event_id,
                    attempt_number=1,
                    status="delivered",
                    started_at=old - timedelta(seconds=1),
                    completed_at=old,
                )
                for event_id in ids
            ]
        )
        db.commit()
    start = Barrier(4)

    def clean(_):
        start.wait(10)
        return worker.cleanup_terminal_events(now=now, batch_size=20)

    with ThreadPoolExecutor(4) as pool:
        deleted_per_worker = list(pool.map(clean, range(4)))

    assert sum(deleted_per_worker) == 60
    with postgres() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == 0
        assert db.scalar(select(func.count()).select_from(DeliveryAttempt)) == 0


def test_claim_events_uses_postgres_clock_not_skewed_python_clock(postgres, monkeypatch):
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 60)
    with postgres() as db:
        db_now = db.scalar(select(func.transaction_timestamp()))
        event = Event(
            event_type="test.clock",
            payload={},
            status="processing",
            attempts=1,
            processing_started_at=db_now,
        )
        db.add(event)
        db.commit()
        event_id = event.id

    class SkewedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return db_now + timedelta(hours=2)

    monkeypatch.setattr(worker, "datetime", SkewedDateTime)
    assert worker.claim_events() == []
    with postgres() as db:
        assert db.get(Event, event_id).status == "processing"


def test_retry_matches_what_jsonb_returns(postgres):
    """JSONB returns -0.0 as 0.0 and 1e16 as an integer."""

    def post(key, payload):
        body = receiver.EventCreate(event_type="order.created", payload=payload)
        request = Request({"type": "http", "method": "POST", "path": "/v1/events", "headers": []})
        response = Response(status_code=202)
        with postgres() as db:
            try:
                receiver.create_event(body, request, response, idempotency_key=key, db=db, _=None)
            except HTTPException as exc:
                return exc.status_code
        return response.status_code

    for key, raw in (
        ("exponent", '{"amount": 1e2}'),
        ("zero", '{"zero": -0.0}'),
        ("large", '{"large": 1e16}'),
        ("inexact", '{"large": 1e23}'),
        ("flag", '{"flag": true}'),
    ):
        assert [post(key, json.loads(raw)) for _ in range(2)] == [202, 200], raw
    assert post("flag", {"flag": 1}) == 409
    assert post("exponent", {"amount": 100}) == 200


def replay_at_once(postgres, event_ids, key):
    """Replay with one key in two requests that both look before either commits."""
    both_looked = Barrier(2)
    event.listen(postgres, "before_commit", lambda _session: both_looked.wait(10))

    def post(event_id):
        response = Response(status_code=202)
        request = Request({"type": "http", "method": "POST", "path": "/replay", "headers": []})
        with postgres() as db:
            try:
                stored = receiver.replay_event(event_id, request, response, db, None, key)
            except HTTPException as exc:
                return exc.status_code, None
        return response.status_code, stored.id

    with ThreadPoolExecutor(2) as pool:
        return list(pool.map(post, event_ids))


def test_two_replays_with_one_key_store_one_event(postgres):
    (event_id,) = add_events(postgres, 1)

    (first_code, first), (second_code, second) = replay_at_once(postgres, [event_id] * 2, "replay-1")

    assert sorted((first_code, second_code)) == [200, 202]
    assert first == second != event_id
    with postgres() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == 2


def test_two_replays_of_different_events_with_one_key_conflict(postgres):
    results = replay_at_once(postgres, add_events(postgres, 2), "replay-1")

    assert sorted(code for code, _ in results) == [202, 409]
    with postgres() as db:
        assert db.scalar(select(func.count()).select_from(Event)) == 3


def test_postgres_enforces_event_and_attempt_timestamp_invariants(postgres):
    engine = postgres.kw["bind"]
    now = datetime.now(timezone.utc)

    # All valid Event states are accepted via raw SQL.
    valid_events = [
        (uuid4(), "pending", None, None, None),
        (uuid4(), "processing", now, None, None),
        (uuid4(), "retry_scheduled", None, now + timedelta(seconds=10), None),
        (uuid4(), "delivered", None, None, now),
        (uuid4(), "failed", None, None, None),
    ]
    with engine.begin() as conn:
        for eid, status, proc_at, next_at, deliv_at in valid_events:
            conn.execute(
                text(
                    "INSERT INTO events (id, event_type, payload, status, processing_started_at, next_attempt_at, delivered_at) "
                    "VALUES (:id, 'test.valid', '{}'::jsonb, :status, :proc_at, :next_at, :deliv_at)"
                ),
                {"id": eid, "status": status, "proc_at": proc_at, "next_at": next_at, "deliv_at": deliv_at},
            )

    # Invalid raw SQL Event updates are rejected by PostgreSQL.
    pending_id = valid_events[0][0]
    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE events SET status = 'processing' WHERE id = :id"),
                {"id": pending_id},
            )

    # All valid DeliveryAttempt states are accepted via raw SQL.
    valid_attempts = [
        (1, "processing", now, None, None),
        (2, "retry_scheduled", now, now + timedelta(seconds=1), now + timedelta(seconds=10)),
        (3, "delivered", now, now + timedelta(seconds=1), None),
        (4, "failed", now, now + timedelta(seconds=1), None),
        (5, "interrupted", now, now + timedelta(seconds=1), None),
    ]
    with engine.begin() as conn:
        for num, status, started_at, completed_at, next_retry_at in valid_attempts:
            conn.execute(
                text(
                    "INSERT INTO delivery_attempts "
                    "(id, event_id, attempt_number, status, started_at, completed_at, next_retry_at) "
                    "VALUES (:id, :eid, :num, :status, :started_at, :completed_at, :next_retry_at)"
                ),
                {
                    "id": uuid4(),
                    "eid": pending_id,
                    "num": num,
                    "status": status,
                    "started_at": started_at,
                    "completed_at": completed_at,
                    "next_retry_at": next_retry_at,
                },
            )


def _prepare_pre_0005_schema(postgres_url, migrate, tmp_path):
    """Apply migrations 0001..0004 without 0005, returning the full migrations dir."""
    migrations_dir = Path(__file__).resolve().parents[1] / "migrations"
    pre_dir = tmp_path / "pre_0005"
    pre_dir.mkdir()
    for path in sorted(migrations_dir.glob("*.sql")):
        if not path.name.startswith("0005_"):
            (pre_dir / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    migrate(migration_dir=pre_dir)
    return migrations_dir


def test_migration_0005_succeeds_with_consistent_existing_records(postgres_url, migrate, tmp_path):
    migrations_dir = _prepare_pre_0005_schema(postgres_url, migrate, tmp_path)
    engine = create_engine(postgres_url)
    now = datetime.now(timezone.utc)
    try:
        with engine.begin() as conn:
            event_id = uuid4()
            conn.execute(
                text(
                    "INSERT INTO events (id, event_type, payload, status, delivered_at) "
                    "VALUES (:id, 'test.ok', '{}'::jsonb, 'delivered', :now)"
                ),
                {"id": event_id, "now": now},
            )
            conn.execute(
                text(
                    "INSERT INTO delivery_attempts "
                    "(id, event_id, attempt_number, status, started_at, completed_at) "
                    "VALUES (:id, :eid, 1, 'delivered', :started, :completed)"
                ),
                {"id": uuid4(), "eid": event_id, "started": now, "completed": now + timedelta(seconds=1)},
            )

        assert migrate(migration_dir=migrations_dir) == [
            "0005_payload_digest.sql",
            "0005_replay_idempotency.sql",
            "0005_timestamp_invariants.sql",
        ]
        with engine.connect() as conn:
            constraints = {
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT conname FROM pg_constraint "
                        "WHERE connamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())"
                    )
                ).all()
            }
            assert "ck_events_timestamp_invariants" in constraints
            assert "ck_delivery_attempts_timestamp_invariants" in constraints
    finally:
        engine.dispose()


def test_migration_0005_fails_actionably_on_inconsistent_existing_records(postgres_url, migrate, tmp_path):
    import psycopg

    migrations_dir = _prepare_pre_0005_schema(postgres_url, migrate, tmp_path)
    engine = create_engine(postgres_url)
    now = datetime.now(timezone.utc)
    bad_event_id = uuid4()
    bad_attempt_id = uuid4()
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO events (id, event_type, payload, status, processing_started_at) "
                    "VALUES (:id, 'test.bad', '{}'::jsonb, 'processing', NULL)"
                ),
                {"id": bad_event_id},
            )
            conn.execute(
                text(
                    "INSERT INTO delivery_attempts "
                    "(id, event_id, attempt_number, status, started_at, completed_at) "
                    "VALUES (:id, :eid, 1, 'delivered', :started, NULL)"
                ),
                {"id": bad_attempt_id, "eid": bad_event_id, "started": now},
            )

        with pytest.raises(psycopg.errors.CheckViolation) as exc_info:
            migrate(migration_dir=migrations_dir)

        message = str(exc_info.value)
        assert "0005_timestamp_invariants.sql" in message
        assert "1 invalid events row(s)" in message
        assert str(bad_event_id) in message
        assert "1 invalid delivery_attempts row(s)" in message
        assert str(bad_attempt_id) in message

        with engine.connect() as conn:
            versions = conn.execute(text("SELECT version FROM schema_migrations")).scalars().all()
            assert "0005_timestamp_invariants.sql" not in versions
    finally:
        engine.dispose()


def test_concurrent_schema_versions_and_activations(postgres):
    def create(n):
        with postgres() as db:
            body = schema_api.SchemaCreate(schema_id="order", document={"title": str(n)})
            return routes["create_version"](body, db).version

    def activate(version):
        with postgres() as db:
            routes["activate_version"]("order", version, db)

    routes = {
        route.name: route.endpoint
        for route in schema_api.create_schema_router(receiver.require_api_key).routes
    }
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sorted(pool.map(create, range(16))) == list(range(1, 17))
        list(pool.map(activate, [*range(1, 17), *range(1, 17)]))

    with postgres() as db:
        sequences = db.scalars(select(EventSchemaActivation.sequence)).all()
        assert len(sequences) == len(set(sequences)) == 16
        listed = routes["list_versions"]("order", 50, 0, db)
    assert [item.status for item in listed.items].count("active") == 1
    assert [item.status for item in listed.items].count("superseded") == 15


def test_schema_versions_cannot_be_changed_or_deleted(postgres):
    with postgres() as db:
        db.add(EventSchemaVersion(schema_id="order", version=1, document={"type": "object"}))
        db.commit()

    engine = postgres.kw["bind"]
    with engine.begin() as connection:
        updated = connection.execute(
            text("""UPDATE event_schema_versions SET document = '{}'::jsonb""")
        )
        deleted = connection.execute(text("DELETE FROM event_schema_versions"))
    assert (updated.rowcount, deleted.rowcount) == (0, 0)
    with postgres() as db:
        assert db.get(EventSchemaVersion, ("order", 1)).document == {"type": "object"}

    # An event cannot name a version that does not exist, or only half of one.
    for identity in ({"schema_id": "order", "schema_version": 2}, {"schema_id": "order"}):
        with pytest.raises(IntegrityError):
            add_events(postgres, 1, **identity)


def test_migration_adds_the_registry_to_a_database_with_events(
    postgres_url, migrate, tmp_path
):
    migration_dir = Path(__file__).resolve().parents[1] / "migrations"
    for path in migration_dir.glob("*.sql"):
        if path.name < "0007":
            (tmp_path / path.name).write_text(path.read_text())
    migrate(migration_dir=tmp_path)
    engine = create_engine(postgres_url)
    insert = text(
        "INSERT INTO events (id, event_type, payload, status, attempts, created_at, delivered_at) "
        "VALUES (gen_random_uuid(), 'old.event', '{}', 'delivered', 1, now(), now())"
    )
    with engine.begin() as connection:
        connection.execute(insert)

    assert migrate() == [
        "0007_event_schema_registry.sql",
        "0008_audit_log_hash_chain.sql",
    ]

    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT schema_id, schema_version FROM events")
        ).one()
    engine.dispose()
    assert tuple(row) == (None, None)


def test_duplicate_delivery_crash_window_against_real_destination(postgres, monkeypatch):
    """Reproduce the at-least-once crash window against a real local HTTP destination."""
    received = []
    received_lock = threading.Lock()

    class DestinationHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length)
            with received_lock:
                received.append(
                    SimpleNamespace(
                        path=self.path,
                        idempotency_key=self.headers.get("Idempotency-Key"),
                        body=json.loads(raw_body.decode("utf-8")),
                    )
                )
            self.send_response(204)
            self.end_headers()

        def log_message(self, format, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DestinationHandler)
    port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    monkeypatch.setattr(worker, "DELIVERY_URL", f"http://127.0.0.1:{port}/webhooks/destination")
    monkeypatch.setattr(worker, "ALLOW_INSECURE_HTTP_DESTINATIONS", True)
    monkeypatch.setattr(worker, "DELIVERY_ALLOWED_HOSTS", (f"127.0.0.1:{port}",))
    monkeypatch.setattr(worker, "PROCESSING_LEASE", 5)
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 3)

    crash_armed = True

    def fail_outcome_commit(_session):
        if crash_armed:
            raise RuntimeError("simulated worker crash before outcome commit")

    try:
        first_now = datetime.now(timezone.utc)
        with postgres() as db:
            db_event = Event(event_type="order.created", payload={"id": "ord_crash_1"})
            db.add(db_event)
            db.commit()
            event_id = db_event.id

        claimed = worker.claim_events(now=first_now)
        assert len(claimed) == 1
        claimed_event_id, first_attempt_id = claimed[0]
        assert claimed_event_id == event_id

        # Accept and record the first HTTP delivery, then crash before committing the outcome.
        event.listen(postgres, "before_commit", fail_outcome_commit)
        with pytest.raises(RuntimeError, match="simulated worker crash"):
            worker.deliver_event(event_id, first_attempt_id)
        crash_armed = False
        event.remove(postgres, "before_commit", fail_outcome_commit)

        with received_lock:
            assert len(received) == 1
        with postgres() as db:
            stored_event = db.get(Event, event_id)
            first_attempt = db.get(DeliveryAttempt, first_attempt_id)
            assert stored_event.status == "processing"
            assert stored_event.attempts == 1
            assert stored_event.delivered_at is None
            assert first_attempt.status == "processing"

        # Expire the processing lease and reclaim with a second worker.
        reclaim_now = first_now + timedelta(seconds=worker.PROCESSING_LEASE + 1)
        reclaimed = worker.claim_events(now=reclaim_now)
        assert len(reclaimed) == 1
        reclaimed_event_id, second_attempt_id = reclaimed[0]
        assert reclaimed_event_id == event_id
        assert second_attempt_id != first_attempt_id

        worker.deliver_event(event_id, second_attempt_id)

        # A stale completion from the interrupted first attempt must not overwrite the newer attempt.
        stale_transport = httpx.MockTransport(lambda _request: httpx.Response(500))
        with httpx.Client(transport=stale_transport) as stale_client:
            stale_outcome = worker.send_and_record(
                {"id": str(event_id), "event_type": "order.created", "payload": {"id": "ord_crash_1"}},
                event_id,
                first_attempt_id,
                client=stale_client,
            )
        assert stale_outcome is None

        with received_lock:
            assert len(received) == 2
            first_req, second_req = received

        assert first_req.path == "/webhooks/destination"
        assert second_req.path == "/webhooks/destination"
        assert first_req.body["id"] == str(event_id)
        assert second_req.body["id"] == str(event_id)
        assert first_req.body == second_req.body
        assert first_req.idempotency_key == str(event_id)
        assert second_req.idempotency_key == str(event_id)

        with postgres() as db:
            stored_event = db.get(Event, event_id)
            attempts = db.scalars(
                select(DeliveryAttempt)
                .where(DeliveryAttempt.event_id == event_id)
                .order_by(DeliveryAttempt.attempt_number)
            ).all()
            assert stored_event.status == "delivered"
            assert stored_event.attempts == 2
            assert stored_event.delivered_at is not None
            assert stored_event.processing_started_at is None
            assert stored_event.last_error is None
            assert [(a.attempt_number, a.status) for a in attempts] == [
                (1, "interrupted"),
                (2, "delivered"),
            ]
            assert attempts[0].completed_at is not None
            assert "lease expired" in (attempts[0].error or "").lower()
            assert attempts[1].response_status == 204
            assert attempts[1].completed_at is not None
    finally:
        if event.contains(postgres, "before_commit", fail_outcome_commit):
            event.remove(postgres, "before_commit", fail_outcome_commit)
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)
        assert not server_thread.is_alive()


def test_audit_log_concurrent_replays_produce_linear_hash_chain(postgres):
    original_id = next(iter(add_events(postgres, 1)))
    worker_count = 8
    start = Barrier(worker_count)

    def replay(idx):
        response = Response(status_code=202)
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": f"/v1/events/{original_id}/replay",
                "headers": [(b"x-request-id", f"concurrent-replay-{idx}".encode())],
            }
        )
        start.wait(10)
        with postgres() as db:
            stored = receiver.replay_event(
                original_id, request, response, db, None, None
            )
            return stored.id

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        replayed_ids = list(pool.map(replay, range(worker_count)))

    assert len(set(replayed_ids)) == worker_count
    with postgres() as db:
        rows = db.scalars(select(AuditLog).order_by(AuditLog.seq.asc())).all()
        assert [row.seq for row in rows] == list(range(1, worker_count + 1))
        prev_hashes = [row.prev_hash for row in rows]
        assert prev_hashes[0] == GENESIS_HASH
        assert prev_hashes[1:] == [row.entry_hash for row in rows[:-1]]
        assert len(set(prev_hashes)) == worker_count
        result = verify_audit_log_chain(db)
        assert result.ok is True
        assert result.checked_count == worker_count
        assert result.failure is None


def test_audit_log_verifier_detects_modified_row(postgres):
    original_id = next(iter(add_events(postgres, 1)))
    for idx in range(3):
        with postgres() as db:
            request = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": f"/v1/events/{original_id}/replay",
                    "headers": [(b"x-request-id", f"mod-{idx}".encode())],
                }
            )
            receiver.replay_event(
                original_id, request, Response(status_code=202), db, None, None
            )

    with postgres() as db:
        target = db.scalar(select(AuditLog).where(AuditLog.seq == 2))
        target_id = str(target.id)

    tampered_event_id = str(uuid4())
    engine = postgres.kw["bind"]
    with engine.begin() as conn:
        conn.execute(
            text("ALTER TABLE audit_logs DISABLE TRIGGER audit_logs_no_update_delete")
        )
        try:
            conn.execute(
                text(
                    "UPDATE audit_logs "
                    "SET metadata = jsonb_set(metadata, '{original_event_id}', "
                    "to_jsonb(CAST(:tampered AS text))) "
                    "WHERE seq = 2"
                ),
                {"tampered": tampered_event_id},
            )
        finally:
            conn.execute(
                text(
                    "ALTER TABLE audit_logs ENABLE TRIGGER audit_logs_no_update_delete"
                )
            )

    with postgres() as db:
        result = verify_audit_log_chain(db)
    assert result.ok is False
    assert result.failure is not None
    assert result.failure.reason == "entry_hash_mismatch"
    assert result.failure.seq == 2
    assert result.failure.id == target_id
    assert tampered_event_id not in repr(result)


def test_audit_log_verifier_detects_deleted_middle_row(postgres):
    original_id = next(iter(add_events(postgres, 1)))
    for idx in range(3):
        with postgres() as db:
            request = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": f"/v1/events/{original_id}/replay",
                    "headers": [(b"x-request-id", f"del-{idx}".encode())],
                }
            )
            receiver.replay_event(
                original_id, request, Response(status_code=202), db, None, None
            )

    with postgres() as db:
        row3_id = str(db.scalar(select(AuditLog).where(AuditLog.seq == 3)).id)

    engine = postgres.kw["bind"]
    with engine.begin() as conn:
        conn.execute(
            text("ALTER TABLE audit_logs DISABLE TRIGGER audit_logs_no_update_delete")
        )
        try:
            conn.execute(text("DELETE FROM audit_logs WHERE seq = 2"))
        finally:
            conn.execute(
                text(
                    "ALTER TABLE audit_logs ENABLE TRIGGER audit_logs_no_update_delete"
                )
            )

    with postgres() as db:
        result = verify_audit_log_chain(db)
    assert result.ok is False
    assert result.failure is not None
    assert result.failure.reason == "sequence_gap"
    assert result.failure.seq == 3
    assert result.failure.id == row3_id


def test_migration_0008_backfills_legacy_audit_rows_and_chains_new_appends(
    postgres_url, migrate, tmp_path
):
    migrations_dir = Path(__file__).resolve().parents[1] / "migrations"
    pre_dir = tmp_path / "pre_0008"
    pre_dir.mkdir()
    for path in sorted(migrations_dir.glob("*.sql")):
        if path.name < "0008":
            (pre_dir / path.name).write_text(
                path.read_text(encoding="utf-8"), encoding="utf-8"
            )
    migrate(migration_dir=pre_dir)

    t1 = datetime(2026, 1, 1, 12, 0, 0, 123456, tzinfo=timezone.utc)
    t2 = datetime(2026, 1, 1, 12, 0, 1, 654321, tzinfo=timezone.utc)
    t3 = datetime(2026, 1, 1, 12, 0, 2, 0, tzinfo=timezone.utc)
    id_a, id_b = sorted([uuid4(), uuid4()])
    orig_1, replay_1 = uuid4(), uuid4()
    orig_2, replay_2 = uuid4(), uuid4()

    engine = create_engine(postgres_url)
    try:
        with engine.begin() as conn:
            insert_sql = text(
                "INSERT INTO audit_logs "
                "(id, occurred_at, action, resource_type, resource_id, "
                "actor_id, request_id, metadata) "
                "VALUES (:id, :occurred_at, :action, :resource_type, :resource_id, "
                ":actor_id, :request_id, CAST(:metadata AS jsonb))"
            )
            conn.execute(
                insert_sql,
                [
                    {
                        "id": uuid4(),
                        "occurred_at": t1,
                        "action": "event.replayed",
                        "resource_type": "event",
                        "resource_id": str(orig_1),
                        "actor_id": None,
                        "request_id": "legacy-req-1",
                        "metadata": json.dumps(
                            {
                                "replayed_event_id": str(replay_1),
                                "original_event_id": str(orig_1),
                            }
                        ),
                    },
                    {
                        "id": uuid4(),
                        "occurred_at": t2,
                        "action": "event.replayed",
                        "resource_type": "event",
                        "resource_id": str(orig_2),
                        "actor_id": "legacy-admin",
                        "request_id": None,
                        "metadata": json.dumps(
                            {
                                "original_event_id": str(orig_2),
                                "replayed_event_id": str(replay_2),
                            }
                        ),
                    },
                    {
                        "id": id_b,
                        "occurred_at": t3,
                        "action": "destination.created",
                        "resource_type": "destination",
                        "resource_id": "dest-b",
                        "actor_id": None,
                        "request_id": None,
                        "metadata": "{}",
                    },
                    {
                        "id": id_a,
                        "occurred_at": t3,
                        "action": "secret.rotated",
                        "resource_type": "secret",
                        "resource_id": "sec-a",
                        "actor_id": None,
                        "request_id": "legacy-req-4",
                        "metadata": "{}",
                    },
                ],
            )

        assert migrate(migration_dir=migrations_dir) == [
            "0008_audit_log_hash_chain.sql"
        ]

        factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        with factory() as db:
            rows = db.scalars(select(AuditLog).order_by(AuditLog.seq.asc())).all()
            assert [row.seq for row in rows] == [1, 2, 3, 4]
            assert rows[0].prev_hash == GENESIS_HASH
            assert [rows[2].id, rows[3].id] == [id_a, id_b]
            backfilled = verify_audit_log_chain(db)
            assert backfilled.ok is True
            assert backfilled.checked_count == 4

            new_orig, new_replay = uuid4(), uuid4()
            db.add(
                AuditLog(
                    action="event.replayed",
                    resource_type="event",
                    resource_id=str(new_orig),
                    request_id="post-0008-append",
                    audit_metadata={
                        "original_event_id": str(new_orig),
                        "replayed_event_id": str(new_replay),
                    },
                )
            )
            db.commit()

        with factory() as db:
            after_append = verify_audit_log_chain(db)
            assert after_append.ok is True
            assert after_append.checked_count == 5
    finally:
        engine.dispose()
