"""Compare PostgreSQL claim throughput for unordered and ordered event queues.

Run with TEST_DATABASE_URL set to a disposable PostgreSQL database:
    python scripts/benchmark_ordering.py --events 10000 --workers 8
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, delete
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DATABASE_URL", os.getenv("TEST_DATABASE_URL", "sqlite://"))

from app.db.models import Event, Destination, DestinationDelivery, DestinationAttempt
from app.db.migrate import migrate
from app.worker import main as worker


def benchmark(factory, count: int, workers: int, ordered_groups: int) -> float:
    with factory() as db:
        for model in (DestinationAttempt, DestinationDelivery, Event):
            db.execute(delete(model))
        destination = Destination(name="benchmark", url="https://8.8.8.8")
        db.add(destination)
        db.flush()
        for index in range(count):
            event = Event(id=uuid4(), event_type="benchmark.event", payload={}, destination_ids=[str(destination.id)])
            db.add(event)
            db.flush()
            db.add(DestinationDelivery(
                event_id=event.id, destination_id=destination.id, target_url=destination.url,
                ordering_key=f"group-{index % ordered_groups}" if ordered_groups else None,
                ordering_position=index // ordered_groups + 1 if ordered_groups else None,
            ))
        db.commit()

    completed = 0
    completion_lock = threading.Lock()

    def run() -> None:
        nonlocal completed
        while True:
            with completion_lock:
                if completed >= count:
                    return
            claims = worker.claim_events(batch_size=1, work_model=DestinationDelivery, attempt_model=DestinationAttempt)
            if not claims:
                time.sleep(0.001)
                continue
            event_id, attempt_id = claims[0]
            with factory() as db, db.begin():
                event = db.get(DestinationDelivery, event_id)
                event.status = "delivered"
                event.delivered_at = worker._db_now(db)
                event.processing_started_at = None
                attempt = db.get(DestinationAttempt, attempt_id)
                attempt.status = "delivered"
                attempt.completed_at = event.delivered_at
            with completion_lock:
                completed += 1

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(lambda _index: run(), range(workers)))
    return time.perf_counter() - started


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=2000)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    if args.events < 1 or args.workers < 1:
        parser.error("--events and --workers must be positive")
    raw_url = os.getenv("TEST_DATABASE_URL")
    if not raw_url:
        parser.error("TEST_DATABASE_URL must point to a disposable PostgreSQL database")

    server_url = make_url(raw_url)
    schema = f"relaygrid_bench_{uuid4().hex}"
    server = create_engine(server_url.set(drivername="postgresql+psycopg"))
    with server.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    scoped_url = server_url.update_query_dict({"options": f"-csearch_path={schema}"})
    engine = create_engine(scoped_url.set(drivername="postgresql+psycopg"))
    old_session_factory = worker.SessionLocal
    try:
        migrate(dsn=scoped_url.set(drivername="postgresql").render_as_string(hide_password=False))
        factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        worker.SessionLocal = factory
        results = {}
        for label, groups in (("unordered", 0), ("ordered_many_groups", args.workers), ("ordered_one_group", 1)):
            seconds = benchmark(factory, args.events, args.workers, groups)
            results[label] = args.events / seconds
            print(f"{label}: {results[label]:.1f} claims/s ({seconds:.3f}s)")
        print(f"many_groups_vs_unordered: {results['ordered_many_groups'] / results['unordered']:.3f}x")
        print(f"one_group_vs_unordered: {results['ordered_one_group'] / results['unordered']:.3f}x")
    finally:
        worker.SessionLocal = old_session_factory
        engine.dispose()
        with server.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        server.dispose()


if __name__ == "__main__":
    main()
