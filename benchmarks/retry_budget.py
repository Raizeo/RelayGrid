"""Retry sends and first-attempt latency during an outage, with and without a retry budget.

Needs a scratch PostgreSQL database; it empties the delivery tables.

    DATABASE_URL=postgresql://... python -m app.db.migrate
    DATABASE_URL=postgresql://... python -m benchmarks.retry_budget
"""
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx
from sqlalchemy import delete

from app.db.models import DeliveryAttempt, Event, RetryReservation
from app.worker import main as worker

BACKLOG, ARRIVALS_PER_SECOND, SECONDS, WORKERS, BATCH = 200, 20, 15, 2, 4


def run(budget: int) -> None:
    worker.RETRY_BUDGET_MAX, worker.RETRY_BUDGET_WINDOW = budget, 5.0
    worker.BACKOFF_BASE, worker.BACKOFF_MAX, worker.MAX_ATTEMPTS = 0.2, 1.0, 5
    with worker.SessionLocal() as db, db.begin():
        for model in (DeliveryAttempt, Event, RetryReservation):
            db.execute(delete(model))

    created: dict[str, float] = {}
    latency: dict[str, float] = {}
    sends = 0
    seen: set[str] = set()
    lock = threading.Lock()
    stop = threading.Event()

    def add(count: int, kind: str) -> None:
        with worker.SessionLocal() as db, db.begin():
            events = [Event(event_type=kind, payload={}, created_at=datetime.now(timezone.utc)) for _ in range(count)]
            db.add_all(events)
            db.flush()
            created.update({str(event.id): time.monotonic() for event in events if kind == "new"})

    def outage(request: httpx.Request) -> httpx.Response:
        nonlocal sends
        time.sleep(0.02)
        event_id = json.loads(request.content)["id"]
        with lock:
            sends += 1
            seen.add(event_id)
            if event_id in created:
                latency.setdefault(event_id, time.monotonic() - created[event_id])
        return httpx.Response(503)

    def work() -> None:
        with httpx.Client(transport=httpx.MockTransport(outage)) as client, ThreadPoolExecutor(BATCH) as pool:
            while not stop.is_set():
                claimed = worker.claim_events(batch_size=BATCH)
                list(pool.map(lambda ids: worker.deliver_event(*ids, client=client), claimed))
                if not claimed:
                    stop.wait(0.05)

    add(BACKLOG, "backlog")
    threads = [threading.Thread(target=work) for _ in range(WORKERS)]
    for thread in threads:
        thread.start()
    for _ in range(SECONDS * ARRIVALS_PER_SECOND):
        add(1, "new")
        time.sleep(1 / ARRIVALS_PER_SECOND)
    stop.set()
    for thread in threads:
        thread.join()

    # An event never sent counts as having waited until the end of the run.
    end = time.monotonic()
    waits = sorted(latency.get(key, end - at) for key, at in created.items())
    retries = sends - len(seen)
    print(
        f"budget={budget or 'off':<4} sends={sends:<5} retries={retries:<5} new={len(created)} "
        f"new_sent={len(latency)} p50={waits[len(waits) // 2]:.2f}s p95={waits[int(len(waits) * 0.95)]:.2f}s"
    )


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    for budget in (0, 20):
        run(budget)
