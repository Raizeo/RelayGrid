"""Measures how fast the worker delivers events that are already stored."""

import threading
import time
from dataclasses import asdict, dataclass, field

import psycopg
from psycopg.types.json import Jsonb
from sqlalchemy.engine import URL

from benchmarks.harness import (
    EVENT_TYPE_PREFIX,
    BenchmarkError,
    ProbedProcess,
    connect,
    make_report,
    new_run_id,
    payload_of_size,
    temporary_schema,
    utc_now,
    wait_for,
)
from benchmarks.receiver import ReceiverConfig, running_receiver
from benchmarks.stats import percentile, summarize_ms

BACKLOG, PACED = "backlog", "paced"
HISTORY_TYPE = EVENT_TYPE_PREFIX + "history"
LOAD_TYPE = EVENT_TYPE_PREFIX + "load"

# Nine in ten are delivered, the others failed. All are older than the load.
SEED_HISTORY = """
WITH seeded AS (
    INSERT INTO events
        (id, event_type, payload, status, attempts, created_at, delivered_at, last_error, error_code)
    SELECT gen_random_uuid(), %(type)s, %(payload)s,
        CASE WHEN n %% 10 = 0 THEN 'failed' ELSE 'delivered' END, 1, at,
        CASE WHEN n %% 10 = 0 THEN NULL ELSE at + interval '1 second' END,
        CASE WHEN n %% 10 = 0 THEN 'Destination returned HTTP 400' END,
        CASE WHEN n %% 10 = 0 THEN 'http_4xx_client' END
    FROM (
        SELECT n, now() - interval '1 hour' - n * interval '20 seconds' AS at
        FROM generate_series(1, %(rows)s) AS n
    ) AS numbered
    RETURNING id, status, created_at, error_code
)
INSERT INTO delivery_attempts
    (id, event_id, attempt_number, status, started_at, completed_at, response_status, error_code,
     duration_ms)
SELECT gen_random_uuid(), id, 1, status, created_at, created_at + interval '1 second',
    CASE WHEN status = 'failed' THEN 400 ELSE 200 END, error_code, 1000
FROM seeded
"""
INSERT_LOAD = """
INSERT INTO events (id, event_type, payload, created_at)
SELECT gen_random_uuid(), %(type)s, %(payload)s, %(at)s::timestamptz
FROM generate_series(1, %(rows)s)
"""


# Chosen by the runner, so they cannot be set from the command line.
FIXED_SETTINGS = {
    "WORKER_CONCURRENCY",
    "ALLOW_INSECURE_HTTP_DESTINATIONS",
    "EVENT_RETENTION_DAYS",
    "WORKER_METRICS_PORT",
    "WORKER_HEALTH_HOST",
    "WORKER_HEALTH_PORT",
}


@dataclass(frozen=True)
class DeliveryConfig:
    concurrency: tuple[int, ...] = (1, 4, 16)
    loads: tuple[str, ...] = (BACKLOG, PACED)
    events: int = 500
    # Arrivals per second of the paced load.
    rate: float = 10.0
    payload_bytes: int = 1024
    history_rows: int = 100_000
    drain_timeout_seconds: float = 300.0
    receiver: ReceiverConfig = field(default_factory=ReceiverConfig)
    settings: dict[str, str] = field(default_factory=dict)

    def worker_settings(self, concurrency: int, port: int) -> dict[str, str]:
        address = f"127.0.0.1:{port}"
        return {
            # Claims are limited to the smaller of batch size and concurrency.
            "WORKER_BATCH_SIZE": str(concurrency),
            "DELIVERY_TIMEOUT_SECONDS": "2",
            "RETRY_BACKOFF_BASE_SECONDS": "0.5",
            "RETRY_BACKOFF_MAX_SECONDS": "5",
            **self.settings,
            "WORKER_CONCURRENCY": str(concurrency),
            "DELIVERY_URL": f"http://{address}/",
            "DELIVERY_ALLOWED_HOSTS": address,
            "ALLOW_INSECURE_HTTP_DESTINATIONS": "true",
            # The history must stay, and two workers must not fight over a port.
            "EVENT_RETENTION_DAYS": "0",
            "WORKER_METRICS_PORT": "0",
        }


def seed_history(connection: psycopg.Connection, rows: int, payload: dict) -> None:
    if rows:
        connection.execute(
            SEED_HISTORY, {"type": HISTORY_TYPE, "payload": Jsonb(payload), "rows": rows}
        )


def clear_load(connection: psycopg.Connection) -> None:
    """Back to only history, with fresh planner statistics."""
    connection.execute("DELETE FROM events WHERE event_type = %s", (LOAD_TYPE,))
    connection.execute("VACUUM (ANALYZE) events, delivery_attempts")


def insert_load(connection: psycopg.Connection, rows: int, payload: Jsonb, at: object) -> None:
    connection.execute(
        INSERT_LOAD, {"type": LOAD_TYPE, "payload": payload, "rows": rows, "at": at}
    )


def insert_paced(
    url: URL, config: DeliveryConfig, payload: Jsonb, stop: threading.Event, failures: list
) -> None:
    """Insert one event at a time at a fixed rate, whether or not the worker keeps up.

    created_at is the time the event was due, so the latency includes any delay here.
    """
    try:
        with connect(url) as connection:
            first = connection.execute("SELECT clock_timestamp()").fetchone()[0]
            started = time.monotonic()
            for number in range(config.events):
                offset = number / config.rate
                if stop.wait(max(0.0, started + offset - time.monotonic())):
                    return
                due = connection.execute(
                    "SELECT %s + %s * interval '1 second'", (first, offset)
                ).fetchone()[0]
                insert_load(connection, 1, payload, due)
    except Exception as error:
        failures.append(error)


def wait_until_terminal(
    connection: psycopg.Connection, config: DeliveryConfig, worker: ProbedProcess, failures: list
) -> bool:
    """Wait for every event to be delivered or failed. False if that takes too long."""
    deadline = time.monotonic() + config.drain_timeout_seconds
    while True:
        finished = connection.execute(
            "SELECT count(*) FROM events "
            "WHERE event_type = %s AND status IN ('delivered', 'failed')",
            (LOAD_TYPE,),
        ).fetchone()[0]
        if finished == config.events:
            return True
        if failures:
            raise BenchmarkError(f"inserting events failed: {type(failures[0]).__name__}")
        worker.check()
        if time.monotonic() > deadline:
            return False
        time.sleep(0.25)


def collect(connection: psycopg.Connection, load: str) -> dict:
    """Results from the rows the worker wrote. Every time is from the database clock."""
    statuses = dict(
        connection.execute(
            "SELECT status, count(*) FROM events WHERE event_type = %s GROUP BY status",
            (LOAD_TYPE,),
        ).fetchall()
    )
    attempts, retries, first_start = connection.execute(
        "SELECT count(*), count(*) FILTER (WHERE a.attempt_number > 1), min(a.started_at) "
        "FROM delivery_attempts AS a JOIN events AS e ON e.id = a.event_id "
        "WHERE e.event_type = %s",
        (LOAD_TYPE,),
    ).fetchone()
    # A backlog waits for the worker to start, which is not part of its latency.
    origin = "%(first)s::timestamptz" if load == BACKLOG else "created_at"
    parameters = {"first": first_start, "type": LOAD_TYPE}
    latencies = [
        float(seconds)
        for (seconds,) in connection.execute(
            f"SELECT extract(epoch FROM delivered_at - {origin}) FROM events "
            "WHERE event_type = %(type)s AND status = 'delivered'",
            parameters,
        )
    ]
    since_start = sorted(
        float(seconds)
        for (seconds,) in connection.execute(
            "SELECT extract(epoch FROM delivered_at - %(first)s::timestamptz) FROM events "
            "WHERE event_type = %(type)s AND status = 'delivered'",
            parameters,
        )
    )
    delivered, duration, early_rate = len(since_start), 0.0, None
    if delivered:
        duration = since_start[-1]
        early = percentile(since_start, 90)
        early_rate = round(0.9 * delivered / early, 2) if early else None
    return {
        "duration_seconds": round(duration, 3),
        "events_delivered": delivered,
        "events_failed": statuses.get("failed", 0),
        "events_unfinished": sum(statuses.values()) - delivered - statuses.get("failed", 0),
        "attempts": attempts,
        "retries": retries,
        "events_per_second": round(delivered / duration, 2) if duration else 0.0,
        # Without the tail, in which the worker only waits for the last retries.
        "events_per_second_first_90_percent": early_rate,
        "latency_ms": summarize_ms(latencies),
    }


def run_scenario(
    url: URL, connection: psycopg.Connection, load: str, concurrency: int, config: DeliveryConfig
) -> dict:
    payload = Jsonb(payload_of_size(config.payload_bytes))
    if load == BACKLOG:
        now = connection.execute("SELECT clock_timestamp()").fetchone()[0]
        insert_load(connection, config.events, payload, now)
        connection.execute("ANALYZE events")
    stop, failures = threading.Event(), []
    with running_receiver(config.receiver) as receiver:
        settings = config.worker_settings(concurrency, receiver.port)
        with ProbedProcess("worker", url, settings) as worker:
            producer = None
            try:
                if load == PACED:
                    wait_for(worker.has_started, worker, "starting the worker")
                    producer = threading.Thread(
                        target=insert_paced, args=(url, config, payload, stop, failures)
                    )
                    producer.start()
                completed = wait_until_terminal(connection, config, worker, failures)
            finally:
                stop.set()
                if producer is not None:
                    producer.join()
            measured = worker.stop()
        received = receiver.stats()
    return {
        "scenario": f"{load}, concurrency {concurrency}",
        "load": load,
        "worker_concurrency": concurrency,
        "worker_batch_size": int(settings["WORKER_BATCH_SIZE"]),
        "offered_rate": config.rate if load == PACED else None,
        "completed": completed,
        **collect(connection, load),
        **measured,
        "receiver": received,
    }


def check_receiver(config: DeliveryConfig) -> None:
    timeout = float(config.worker_settings(1, 1)["DELIVERY_TIMEOUT_SECONDS"])
    if config.receiver.timeout_ratio and config.receiver.timeout_seconds <= timeout:
        raise BenchmarkError(
            f"--timeout-seconds must be longer than the worker's timeout of {timeout:g} seconds"
        )


def run_delivery(url: URL, config: DeliveryConfig, log=print) -> dict:
    """Run every load at every concurrency against the same seeded history."""
    check_receiver(config)
    started_at, run_id, results = utc_now(), new_run_id(), []
    with temporary_schema(url) as scoped, connect(scoped) as connection:
        log(f"Seeding {config.history_rows} historical events")
        seed_history(connection, config.history_rows, payload_of_size(config.payload_bytes))
        for concurrency in config.concurrency:
            for load in config.loads:
                log(f"Delivery: {load}, concurrency {concurrency}")
                clear_load(connection)
                results.append(run_scenario(scoped, connection, load, concurrency, config))
    described = asdict(config) | {"worker_settings": config.worker_settings(1, 0)}
    # These differ between scenarios. The first two are in the results.
    for name in (
        "WORKER_CONCURRENCY",
        "WORKER_BATCH_SIZE",
        "DELIVERY_URL",
        "DELIVERY_ALLOWED_HOSTS",
    ):
        described["worker_settings"].pop(name)
    return make_report("delivery", run_id, started_at, url, described, results)
