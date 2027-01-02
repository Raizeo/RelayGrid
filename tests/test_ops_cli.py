import io
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import inspect, select, text

from app.db.models import DeliveryAttempt, Event
from app.metrics import EXPIRED_LEASES_COUNT, QUEUE_EVENTS, QUEUE_OLDEST_DUE_AGE_SECONDS
from app.ops import cli
from app.worker import main as worker

NOW = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
LEASE = 60.0
SECRET = "do-not-print-me"


@pytest.fixture(autouse=True)
def fixed_settings(monkeypatch):
    monkeypatch.setattr(worker, "_db_now", lambda db: NOW)
    monkeypatch.setattr(worker, "PROCESSING_LEASE", LEASE)
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 3)


@pytest.fixture
def run(database, capsys):
    """Run a command, and return its exit code and output."""

    def command(*argv):
        out = io.StringIO()
        code = cli.main(argv, session_factory=database, out=out)
        assert SECRET not in out.getvalue() + capsys.readouterr().err
        return code, out.getvalue()

    return command


@pytest.fixture
def report(run):
    def command(*argv, code=0):
        actual, output = run(*argv, "--format", "json")
        assert actual == code
        return json.loads(output)

    return command


def add(factory, **values):
    attempt = values.pop("attempt", None)
    with factory() as db:
        event = Event(
            **{"event_type": "test.event", "payload": {"card": SECRET}, "created_at": NOW, **values}
        )
        db.add(event)
        db.flush()
        if attempt:
            db.add(DeliveryAttempt(event_id=event.id, **attempt))
        db.commit()
        return event.id


def add_processing(factory, age, attempts=1, **values):
    """An event that a worker took `age` seconds ago and has not finished."""
    started_at = NOW - timedelta(seconds=age)
    return add(
        factory,
        status="processing",
        attempts=attempts,
        processing_started_at=started_at,
        attempt={"attempt_number": attempts, "started_at": started_at},
        **values,
    )


def stored(factory):
    """Every column of every event and attempt."""
    with factory() as db:
        return sorted(
            str({c.key: getattr(row, c.key) for c in inspect(type(row)).column_attrs})
            for model in (Event, DeliveryAttempt)
            for row in db.scalars(select(model))
        )


def without_ids(factory, event_id):
    with factory() as db:
        attempts = db.scalars(
            select(DeliveryAttempt)
            .where(DeliveryAttempt.event_id == event_id)
            .order_by(DeliveryAttempt.attempt_number)
        ).all()
        return [
            {c.key: getattr(row, c.key) for c in inspect(type(row)).column_attrs if c.key not in ("id", "event_id")}
            for row in (db.get(Event, event_id), *attempts)
        ]


def test_queue_summary_counts_what_is_there(database, report):
    add(database, created_at=NOW - timedelta(seconds=90))
    add(database, status="retry_scheduled", next_attempt_at=NOW, created_at=NOW - timedelta(seconds=300))
    add(
        database,
        status="retry_scheduled",
        next_attempt_at=NOW + timedelta(seconds=1),
        created_at=NOW - timedelta(seconds=900),
    )
    add(database, status="delivered", delivered_at=NOW)
    add(database, status="failed")
    add_processing(database, age=LEASE)
    add_processing(database, age=LEASE - 1)

    summary = report("queue-summary")
    assert summary["events"] == {
        "pending": 1,
        "processing": 2,
        "retry_scheduled": 2,
        "delivered": 1,
        "failed": 1,
    }
    assert summary["checked_at"] == NOW.isoformat()
    assert summary["due"] == 2
    assert summary["oldest_due_age_seconds"] == 300
    assert summary["expired_leases"] == 1

    # The gauges of the worker say the same.
    assert worker.refresh_queue_metrics(force=True)
    for status in ("pending", "retry_scheduled", "processing", "failed"):
        assert QUEUE_EVENTS.labels(status=status)._value.get() == summary["events"][status]
    ages = [QUEUE_OLDEST_DUE_AGE_SECONDS.labels(status=s)._value.get() for s in ("pending", "retry_scheduled")]
    assert max(ages) == summary["oldest_due_age_seconds"]
    assert EXPIRED_LEASES_COUNT._value.get() == summary["expired_leases"]


def test_queue_summary_of_an_empty_queue(report):
    summary = report("queue-summary")
    assert set(summary["events"].values()) == {0}
    assert summary["due"] == summary["expired_leases"] == 0
    assert summary["oldest_due_age_seconds"] is None
    assert summary["error_codes"] == []


def test_error_codes_are_counted_within_the_window(database, report):
    def failed(code, hours):
        at = NOW - timedelta(hours=hours)
        attempt = {"attempt_number": 1, "status": "failed", "started_at": at, "completed_at": at}
        add(database, status="failed", attempt={**attempt, "error_code": code, "error": SECRET})

    for code, hours in (("dns_error", 1), ("read_timeout", 2), ("read_timeout", 24), ("tls_error", 25)):
        failed(code, hours)
    assert report("queue-summary")["error_codes"] == [
        {"error_code": "read_timeout", "attempts": 2},
        {"error_code": "dns_error", "attempts": 1},
    ]
    shorter = report("queue-summary", "--window-hours", "1.5")
    assert shorter["error_window_hours"] == 1.5
    assert shorter["error_codes"] == [{"error_code": "dns_error", "attempts": 1}]


def test_error_codes_stop_at_the_ten_most_common(database, report):
    for number in range(12):
        attempt = {"attempt_number": 1, "status": "failed", "started_at": NOW, "completed_at": NOW}
        add(database, status="failed", attempt={**attempt, "error_code": f"code_{number:02}"})
    codes = report("queue-summary")["error_codes"]
    assert [row["error_code"] for row in codes] == [f"code_{number:02}" for number in range(10)]


def test_expired_leases_lists_the_longest_expired_first(database, report):
    add_processing(database, age=LEASE - 0.001)
    newest = add_processing(database, age=LEASE)
    oldest = add_processing(database, age=LEASE + 90.5, attempts=2, event_type="order.paid")

    found = report("expired-leases")
    assert found["lease_seconds"] == LEASE
    assert found["expired_leases"] == 2
    assert found["events"] == [
        {
            "event_id": str(oldest),
            "event_type": "order.paid",
            "attempts": 2,
            "processing_started_at": (NOW - timedelta(seconds=150.5)).isoformat(),
            "expired_for_seconds": 90.5,
        },
        {
            "event_id": str(newest),
            "event_type": "test.event",
            "attempts": 1,
            "processing_started_at": (NOW - timedelta(seconds=60)).isoformat(),
            "expired_for_seconds": 0,
        },
    ]


def test_limit_bounds_the_list_but_not_the_count(database, report):
    for age in range(100, 105):
        add_processing(database, age=age)
    found = report("expired-leases", "--limit", "2")
    assert [row["expired_for_seconds"] for row in found["events"]] == [44, 43]
    assert found["expired_leases"] == 5

    released = report("release-expired-leases", "--limit", "2", "--apply")
    assert (released["expired_leases"], released["selected"]) == (5, 2)
    assert report("expired-leases")["expired_leases"] == 3


@pytest.mark.parametrize(
    "argv", [["queue-summary"], ["expired-leases"], ["release-expired-leases"]], ids=lambda argv: argv[0]
)
def test_nothing_is_written_without_apply(database, run, argv):
    add_processing(database, age=LEASE + 1)
    add_processing(database, age=LEASE + 1, attempts=3)
    before, statements = stored(database), []
    with database() as db:
        engine = db.get_bind()

    def listen(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.split()[0].upper())
        if engine.dialect.name == "postgresql":
            assert connection.connection.driver_connection.read_only

    sqlalchemy_event.listen(engine, "before_cursor_execute", listen)
    try:
        code, _ = run(*argv)
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", listen)
    assert code == 0
    assert set(statements) <= {"SELECT", "PRAGMA"}
    assert stored(database) == before


def test_dry_run_reports_the_same_as_apply(database, report):
    add_processing(database, age=LEASE + 2)
    add_processing(database, age=LEASE + 1, attempts=3)
    planned = report("release-expired-leases")
    done = report("release-expired-leases", "--apply")
    assert [row["new_status"] for row in planned["events"]] == ["retry_scheduled", "failed"]
    assert (planned.pop("applied"), done.pop("applied")) == (False, True)
    assert planned == done


@pytest.mark.parametrize("last_error", [None, "ReadTimeout: timed out"])
@pytest.mark.parametrize("attempts", [1, 2, 3, 4])
def test_release_leaves_what_a_worker_would_have_left(database, report, attempts, last_error):
    """One event is taken over by a worker. Its twin is released first, and then claimed."""
    claimed = add_processing(database, age=LEASE + 5.25, attempts=attempts, last_error=last_error)
    worker.claim_events(now=NOW)
    released = add_processing(database, age=LEASE + 5.25, attempts=attempts, last_error=last_error)
    assert report("release-expired-leases", "--apply")["selected"] == 1

    event, interrupted = without_ids(database, released)
    assert interrupted["status"] == "interrupted"
    assert interrupted["error_code"] == "lease_expired"
    assert interrupted["duration_ms"] == 65250
    if attempts < 3:
        assert (event["status"], event["error_code"]) == ("retry_scheduled", "lease_expired")
    else:
        assert (event["status"], event["error_code"]) == ("failed", "max_attempts_exhausted")

    worker.claim_events(now=NOW)
    assert without_ids(database, released) == without_ids(database, claimed)


def test_release_leaves_live_and_finished_events_alone(database, report):
    add_processing(database, age=LEASE - 1)
    add(database)
    add(database, status="delivered", delivered_at=NOW)
    before = stored(database)
    assert report("release-expired-leases", "--apply")["selected"] == 0
    assert stored(database) == before


def test_late_worker_cannot_overwrite_a_released_event(database, report, monkeypatch):
    event_id = add_processing(database, age=LEASE + 1)
    with database() as db:
        attempt_id = db.scalar(select(DeliveryAttempt.id))
    report("release-expired-leases", "--apply")
    before = stored(database)

    def answer(request):
        return worker.httpx.Response(204)

    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    with worker.httpx.Client(transport=worker.httpx.MockTransport(answer)) as client:
        assert worker.send_and_record({}, event_id, attempt_id, client) is None
    assert stored(database) == before


@pytest.mark.postgres
def test_release_skips_events_that_somebody_else_has_locked(postgres):
    locked = add_processing(postgres, age=LEASE + 2)
    free = add_processing(postgres, age=LEASE + 1)
    out = io.StringIO()
    with postgres() as other, other.begin():
        other.scalar(select(Event).where(Event.id == locked).with_for_update())
        argv = ["release-expired-leases", "--apply", "--format", "json"]
        assert cli.main(argv, session_factory=postgres, out=out) == 0
    assert [row["event_id"] for row in json.loads(out.getvalue())["events"]] == [str(free)]


@pytest.mark.postgres
def test_release_uses_the_clock_of_the_transaction(postgres, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr("app.worker.main.SessionLocal", postgres)
    clock = worker._db_now
    seen = []

    def now(db):
        seen.extend([clock(db), worker.aware_utc(db.scalar(text("SELECT transaction_timestamp()")))])
        return seen[0]

    monkeypatch.setattr(worker, "_db_now", now)
    event_id = add_processing(postgres, age=LEASE)
    assert cli.main(["release-expired-leases", "--apply"], out=io.StringIO()) == 0
    with postgres() as db:
        assert db.get(Event, event_id).next_attempt_at == seen[0] == seen[1]


@pytest.mark.postgres
def test_queue_summary_reports_the_migrations(postgres):
    def migrations():
        out = io.StringIO()
        assert cli.main(["queue-summary", "--format", "json"], session_factory=postgres, out=out) == 0
        return json.loads(out.getvalue())["migrations"]

    assert migrations()["pending"] == []
    with postgres() as db:
        db.execute(text("DELETE FROM schema_migrations WHERE version = '0004_security_audit_log.sql'"))
        db.commit()
    assert migrations()["pending"] == ["0004_security_audit_log.sql"]


def test_fail_on_expired_changes_only_the_exit_code(database, run):
    for command in ("queue-summary", "expired-leases"):
        assert run(command, "--fail-on-expired")[0] == 0
    add_processing(database, age=LEASE)
    for command in ("queue-summary", "expired-leases"):
        code, output = run(command, "--fail-on-expired")
        assert code == 3
        assert run(command) == (0, output)


def test_table_output(database, run):
    add_processing(database, age=LEASE + 1, event_type="a\x1b[2Jb\n\u00e9")
    _, output = run("expired-leases", "--format", "table")
    assert output == run("expired-leases")[1]
    lines = output.splitlines()
    assert lines[1].split() == ["lease_seconds", "60.0"]
    assert lines[3:5] == ["", "events"]
    assert lines[5].split() == [
        "event_id",
        "event_type",
        "attempts",
        "processing_started_at",
        "expired_for_seconds",
    ]
    # Codes that could move the cursor or start a new row are shown, not sent.
    assert lines[6].split()[1:3] == ["a\\x1b[2Jb\\n\u00e9", "1"]
    assert len(lines) == 7

    _, output = run("release-expired-leases")
    assert output.endswith("\nNothing was changed. Add --apply to release these.\n")
    _, output = run("release-expired-leases", "--apply")
    assert "Nothing was changed" not in output
    _, output = run("expired-leases")
    assert output.endswith("\nevents\nnone\n")
    assert "events.retry_scheduled" in run("queue-summary")[1]


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["drop-everything"],
        ["expired-leases", "--limit", "0"],
        ["expired-leases", "--limit", "1001"],
        ["expired-leases", "--limit", "many"],
        ["expired-leases", "--apply"],
        ["queue-summary", "--window-hours", "0"],
        ["queue-summary", "--window-hours", "nan"],
        ["queue-summary", "--window-hours", "1e9"],
        ["queue-summary", "--format", "xml"],
    ],
    ids=" ".join,
)
def test_wrong_arguments_exit_with_2(argv, capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    assert stopped.value.code == 2
    assert "usage: python -m app.ops" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("database_url", "argv", "code", "expected"),
    [
        pytest.param("", ["--help"], 0, "release-expired-leases", id="help needs no settings"),
        pytest.param("", ["queue-summary"], 1, "error: DATABASE_URL or both", id="no settings"),
        pytest.param(
            f"postgresql://operator:{SECRET}@127.0.0.1:1/relaygrid",
            ["queue-summary"],
            1,
            "error: the database request failed (OperationalError)",
            id="no database",
        ),
        pytest.param("sqlite://", ["expired-leases"], 1, "error: the database request failed", id="no tables"),
        pytest.param(f"{SECRET}@nowhere", ["expired-leases"], 1, "error: ", id="address that is no URL"),
    ],
)
def test_command_line(tmp_path, database_url, argv, code, expected):
    environment = {name: value for name, value in os.environ.items() if not name.startswith("DATABASE_")}
    environment |= {
        "DATABASE_URL": database_url,
        "PYTHONPATH": os.getcwd(),
        "DELIVERY_SIGNING_SECRET": SECRET,
        "RELAYGRID_API_KEY": SECRET,
        "DB_CONNECT_TIMEOUT_SECONDS": "2",
    }
    # From an empty folder, so that a .env file of the developer plays no part.
    result = subprocess.run(
        [sys.executable, "-m", "app.ops", *argv], cwd=tmp_path, env=environment, capture_output=True, text=True
    )
    output = result.stdout + result.stderr
    assert result.returncode == code, output
    assert expected in output
    assert SECRET not in output
    assert "Traceback" not in output
