"""Measures how fast POST /v1/events accepts events."""

import asyncio
import json
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from urllib.parse import urlsplit

import httpx
from sqlalchemy.engine import URL

from benchmarks.harness import (
    EVENT_TYPE_PREFIX,
    LOOPBACK_HOSTS,
    BenchmarkError,
    ProbedProcess,
    connect,
    delete_events,
    free_port,
    make_report,
    new_run_id,
    payload_of_size,
    temporary_schema,
    utc_now,
    wait_for,
)
from benchmarks.stats import summarize_ms

CLOSED_LOOP, OPEN_LOOP = "closed-loop", "open-loop"


@dataclass(frozen=True)
class IngestionConfig:
    payload_bytes: tuple[int, ...] = (1024, 16_384, 262_144)
    modes: tuple[str, ...] = (CLOSED_LOOP, OPEN_LOOP)
    duration_seconds: float = 15.0
    # Stops a closed loop early, or replaces the duration in an open loop.
    max_events: int | None = None
    connections: int = 16
    rate: float = 50.0
    request_timeout_seconds: float = 30.0
    warmup_requests: int = 20
    settings: dict[str, str] = field(default_factory=dict)


@dataclass
class Samples:
    latencies: list[float] = field(default_factory=list)
    dispatch_lags: list[float] = field(default_factory=list)
    errors: Counter[str] = field(default_factory=Counter)
    elapsed: float = 0.0


class Sender:
    def __init__(self, client: httpx.AsyncClient, run_id: str, scenario: str, size: int) -> None:
        self._client = client
        self._scenario = f"bench-{run_id}-{scenario}-{size}"
        self._body = json.dumps(
            {"event_type": EVENT_TYPE_PREFIX + run_id, "payload": payload_of_size(size)}
        ).encode()

    async def send(self, number: int | str, started: float, samples: Samples) -> None:
        """Send one event. Its latency counts from `started`, also if that is in the past."""
        headers = {
            "Content-Type": "application/json",
            "Idempotency-Key": f"{self._scenario}-{number}",
        }
        try:
            response = await self._client.post("/v1/events", content=self._body, headers=headers)
        except httpx.HTTPError as error:
            samples.errors[type(error).__name__] += 1
            return
        if response.status_code == 202:
            samples.latencies.append(time.perf_counter() - started)
        else:
            samples.errors[f"HTTP {response.status_code}"] += 1


async def closed_loop(sender: Sender, config: IngestionConfig) -> Samples:
    """A fixed number of clients. Each sends its next event after the last answer."""
    samples = Samples()
    limit = config.max_events
    started = time.perf_counter()
    deadline = started + config.duration_seconds
    sent = 0

    async def client() -> None:
        nonlocal sent
        while time.perf_counter() < deadline and (limit is None or sent < limit):
            number = sent
            sent += 1
            await sender.send(number, time.perf_counter(), samples)

    await asyncio.gather(*(client() for _ in range(config.connections)))
    samples.elapsed = time.perf_counter() - started
    return samples


async def open_loop(sender: Sender, config: IngestionConfig) -> Samples:
    """A fixed arrival rate, whether or not the API keeps up.

    Latency counts from the time an event was due. A stall therefore shows up in
    every event it delayed, and not only in the one that was being sent.
    """
    samples = Samples()
    total = config.max_events or max(1, round(config.rate * config.duration_seconds))
    started = time.perf_counter()
    async with asyncio.TaskGroup() as tasks:
        for number in range(total):
            due = started + number / config.rate
            if (delay := due - time.perf_counter()) > 0:
                await asyncio.sleep(delay)
            samples.dispatch_lags.append(max(0.0, time.perf_counter() - due))
            tasks.create_task(sender.send(number, due, samples))
    samples.elapsed = time.perf_counter() - started
    return samples


def summarize(mode: str, size: int, config: IngestionConfig, samples: Samples) -> dict:
    accepted, failed = len(samples.latencies), sum(samples.errors.values())
    return {
        "scenario": f"{mode}, {size} B",
        "mode": mode,
        "payload_bytes": size,
        "offered_rate": config.rate if mode == OPEN_LOOP else None,
        "connections": config.connections,
        "duration_seconds": round(samples.elapsed, 3),
        "events_accepted": accepted,
        "events_per_second": round(accepted / samples.elapsed, 2),
        "error_rate": round(failed / (accepted + failed), 6) if accepted + failed else 0.0,
        "errors": dict(samples.errors),
        "latency_ms": summarize_ms(samples.latencies),
        "dispatch_lag_ms": summarize_ms(samples.dispatch_lags),
    }


async def run_scenario(
    base_url: str, mode: str, size: int, config: IngestionConfig, run_id: str, warmed_up
) -> dict:
    headers = {}
    if api_key := os.getenv("RELAYGRID_API_KEY"):
        headers["X-API-Key"] = api_key
    async with httpx.AsyncClient(
        base_url=base_url,
        headers=headers,
        timeout=httpx.Timeout(config.request_timeout_seconds, pool=None),
        limits=httpx.Limits(
            max_connections=config.connections, max_keepalive_connections=config.connections
        ),
        trust_env=False,
    ) as client:
        sender = Sender(client, run_id, mode, size)
        warmup = Samples()
        await asyncio.gather(
            *(
                sender.send(f"warmup-{number}", time.perf_counter(), warmup)
                for number in range(config.warmup_requests)
            )
        )
        if warmup.errors:
            raise BenchmarkError(f"the warm-up requests failed: {dict(warmup.errors)}")
        warmed_up()
        loop = open_loop if mode == OPEN_LOOP else closed_loop
        return summarize(mode, size, config, await loop(sender, config))


def _is_ready(base_url: str) -> bool:
    try:
        return httpx.get(f"{base_url}/ready", timeout=5, trust_env=False).status_code == 200
    except httpx.HTTPError:
        return False


@contextmanager
def external_monitor(base_url: str, url: URL) -> Iterator[dict]:
    """Samples an API that this benchmark did not start, from the outside."""
    measured = {"peak_connections": None, "rss_bytes": {"start": None, "peak": None}}
    stop = threading.Event()

    def sample(connection, client: httpx.Client) -> None:
        connections = connection.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND backend_type = 'client backend' "
            "AND pid <> pg_backend_pid()"
        ).fetchone()[0]
        measured["peak_connections"] = max(measured["peak_connections"] or 0, connections)
        try:
            metrics = client.get("/metrics").text
        except httpx.HTTPError:
            return
        # Exported on Linux, and so by the API container.
        if match := re.search(r"^process_resident_memory_bytes (\S+)$", metrics, re.MULTILINE):
            rss = measured["rss_bytes"]
            current = int(float(match[1]))
            rss["start"] = rss["start"] or current
            rss["peak"] = max(rss["peak"] or 0, current)

    def watch() -> None:
        with connect(url) as connection, httpx.Client(
            base_url=base_url, timeout=5, trust_env=False
        ) as client:
            while True:
                sample(connection, client)
                if stop.wait(0.5):
                    return

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
        yield measured
    finally:
        stop.set()
        thread.join(15)


def _external_results(
    base_url: str, url: URL, config: IngestionConfig, run_id: str, log
) -> list[dict]:
    if urlsplit(base_url).hostname not in LOOPBACK_HOSTS:
        raise BenchmarkError("--api-url must be on this machine")
    if not _is_ready(base_url):
        raise BenchmarkError(f"no ready API at {base_url}")
    results = []
    try:
        for size in config.payload_bytes:
            for mode in config.modes:
                log(f"Ingestion: {mode}, {size} bytes")
                with external_monitor(base_url, url) as measured:
                    result = asyncio.run(
                        run_scenario(base_url, mode, size, config, run_id, lambda: None)
                    )
                pool = {"peak_connections": measured["peak_connections"]}
                results.append(result | {"db_pool": pool, "rss_bytes": measured["rss_bytes"]})
    finally:
        with connect(url) as connection:
            log(f"Removed {delete_events(connection, EVENT_TYPE_PREFIX + run_id)} synthetic events")
    return results


def _managed_results(url: URL, config: IngestionConfig, run_id: str, log) -> list[dict]:
    results = []
    for size in config.payload_bytes:
        for mode in config.modes:
            log(f"Ingestion: {mode}, {size} bytes")
            port = free_port()
            base_url = f"http://127.0.0.1:{port}"
            # A new schema and process each, so that no scenario inherits rows or memory.
            with (
                temporary_schema(url) as scoped,
                ProbedProcess("api", scoped, config.settings, str(port)) as api,
            ):
                wait_for(lambda: _is_ready(base_url), api, "starting the API")
                result = asyncio.run(
                    run_scenario(base_url, mode, size, config, run_id, api.reset_measurements)
                )
                measured = api.stop()
            results.append(
                result | {"db_pool": measured["db_pool"], "rss_bytes": measured["rss_bytes"]}
            )
    return results


def run_ingestion(url: URL, config: IngestionConfig, api_url: str | None = None, log=print) -> dict:
    """Benchmark an API of our own, or the one that already runs at `api_url`."""
    started_at, run_id = utc_now(), new_run_id()
    if api_url:
        results = _external_results(api_url.rstrip("/"), url, config, run_id, log)
    else:
        results = _managed_results(url, config, run_id, log)
    described = asdict(config) | {"target": "external" if api_url else "managed"}
    return make_report("ingestion", run_id, started_at, url, described, results)
