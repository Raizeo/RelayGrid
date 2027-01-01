"""Compare fair claiming with the previous first-in, first-out claim on PostgreSQL.

    TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:5434/postgres \
        python benchmarks/claim_fairness.py

Everything happens in a schema of its own, which is dropped at the end. Both
strategies pick and lock events and do the same writes through ``claim_events``;
only the selection of the events differs.
"""

import argparse
import os
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DATABASE_URL", "sqlite://")

from sqlalchemy import create_engine, event, select, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.db import migrate as migrations  # noqa: E402
from app.db.models import Event  # noqa: E402
from app.worker import main as worker  # noqa: E402

fair_selection = worker._lock_due_events


def fifo_selection(db, now, limit):
    """The selection before fair claiming (expired leases are selected separately now)."""
    if limit <= 0:
        return []
    return list(
        db.scalars(
            select(Event)
            .where(worker._due(now))
            .order_by(Event.created_at, Event.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )


def seed(engine, groups: dict[str, int], history: int = 0, scheduled: int = 0) -> None:
    """Queue the groups one after the other: every event of a group is older than the next group's."""
    with engine.begin() as connection:
        connection.execute(text("TRUNCATE events CASCADE"))
        # Delivered events that retention has not removed yet, and retries that are not due.
        for status, count in (("delivered", history), ("retry_scheduled", scheduled)):
            connection.execute(
                text(
                    "INSERT INTO events (id, event_type, payload, status, attempts, created_at, next_attempt_at, delivered_at) "
                    "SELECT gen_random_uuid(), 'a', '{}'::jsonb, CAST(:status AS varchar), 1, now() - interval '2 hours', "
                    "CASE WHEN CAST(:status AS varchar) = 'retry_scheduled' THEN now() + interval '1 day' END, "
                    "CASE WHEN CAST(:status AS varchar) = 'delivered' THEN now() END "
                    "FROM generate_series(1, :count)"
                ),
                {"status": status, "count": count},
            )
        start = datetime.now(timezone.utc) - timedelta(hours=1)
        offset = 0
        for name, count in groups.items():
            connection.execute(
                text(
                    "INSERT INTO events (id, event_type, payload, status, attempts, created_at) "
                    "SELECT gen_random_uuid(), :name, '{}'::jsonb, 'pending', 0, "
                    "CAST(:start AS timestamptz) + (:offset + n) * interval '1 millisecond' "
                    "FROM generate_series(1, :count) AS n"
                ),
                {"name": name, "start": start, "offset": offset, "count": count},
            )
            offset += count
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text("VACUUM ANALYZE events"))


def claim_rounds(factory, rounds: int, batch: int):
    """Claim ``rounds`` batches. Returns the milliseconds and the event types of each."""
    worker._fair_cursor = None
    timings, types = [], []
    for _ in range(rounds):
        started = time.perf_counter()
        claimed = worker.claim_events(batch_size=batch)
        timings.append((time.perf_counter() - started) * 1000)
        with factory() as db:
            types.append(list(db.scalars(select(Event.event_type).where(Event.id.in_([i for i, _ in claimed])))))
    return timings, types


def percentile(values, share):
    ordered = sorted(values)
    return ordered[max(0, round(share * len(ordered) + 0.5) - 1)]


def explain(engine, factory, batch: int) -> None:
    """EXPLAIN (ANALYZE, BUFFERS) of the selection statements of one claim."""
    statements = []

    def record(_conn, _cursor, statement, parameters, _context, _many):
        if statement.lstrip().startswith("SELECT") and "FROM events" in statement:
            statements.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    worker._fair_cursor = None
    worker.claim_events(batch_size=batch)
    event.remove(engine, "before_cursor_execute", record)
    shown = set()
    with engine.connect() as connection:
        for statement, parameters in statements:
            if statement in shown:
                continue
            shown.add(statement)
            print("\n" + statement.replace("\n", " "))
            for (line,) in connection.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS) " + statement, parameters):
                print("    " + line)
        connection.rollback()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=50_000, help="queued events (default 50000)")
    parser.add_argument("--history", type=int, default=0, help="delivered events in the table as well")
    parser.add_argument("--scheduled", type=int, default=0, help="retries not yet due in the table as well")
    parser.add_argument("--batch", type=int, default=4, help="claim batch size (default 4)")
    parser.add_argument("--rounds", type=int, default=200, help="timed claims per run (default 200)")
    parser.add_argument("--explain", action="store_true", help="also print the query plans")
    args = parser.parse_args()

    configured = os.getenv("TEST_DATABASE_URL")
    if not configured:
        sys.exit("TEST_DATABASE_URL is not set")
    server = create_engine(make_url(configured).set(drivername="postgresql+psycopg"))
    schema = f"relaygrid_bench_{uuid4().hex}"
    with server.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_engine(server.url.update_query_dict({"options": f"-csearch_path={schema}"}))
    try:
        migrations.migrate(dsn=engine.url.set(drivername="postgresql").render_as_string(hide_password=False))
        factory = sessionmaker(bind=engine, autoflush=False)
        worker.SessionLocal = factory

        scenarios = {
            "single group": {"a": args.rows},
            "noisy neighbor": {"a": args.rows, "b": 5},
            "balanced (10 groups)": {f"g{n}": args.rows // 10 for n in range(10)},
        }
        print(f"history {args.history}, not yet due {args.scheduled}")
        print(f"\n{args.rows} queued, batch {args.batch}, {args.rounds} claims per run")
        print(f"{'scenario':<22}{'claim':<6}{'median ms':>10}{'p95 ms':>9}{'events/s':>10}  rounds that reached b")
        for label, groups in scenarios.items():
            for name, selection in (("fifo", fifo_selection), ("fair", fair_selection)):
                worker._lock_due_events = selection
                seed(engine, groups, args.history, args.scheduled)
                timings, types = claim_rounds(factory, args.rounds, args.batch)
                reached = [number for number, round_types in enumerate(types, 1) if "b" in round_types]
                rate = sum(map(len, types)) / (sum(timings) / 1000)
                print(
                    f"{label:<22}{name:<6}{statistics.median(timings):>10.2f}{percentile(timings, 0.95):>9.2f}"
                    f"{rate:>10.0f}  {(reached or 'none') if 'b' in groups else '-'}"
                )
        worker._lock_due_events = fair_selection

        if args.explain:
            for label in ("single group", "noisy neighbor"):
                print(f"\n=== {label}, {args.rows} queued ===")
                seed(engine, scenarios[label], args.history, args.scheduled)
                explain(engine, factory, args.batch)
    finally:
        engine.dispose()
        with server.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        server.dispose()


if __name__ == "__main__":
    main()
