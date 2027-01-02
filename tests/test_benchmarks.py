import asyncio
import importlib
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from jsonschema import Draft202012Validator
from sqlalchemy.engine import make_url

from benchmarks import __main__ as cli
from benchmarks import probe
from benchmarks.harness import (
    BenchmarkError,
    child_environment,
    connect,
    database_url,
    delete_events,
    leftovers,
    parse_overrides,
    payload_of_size,
    temporary_schema,
)
from benchmarks.ingestion import IngestionConfig, closed_loop, open_loop
from benchmarks.receiver import ReceiverConfig, running_receiver
from benchmarks.stats import percentile, summarize_ms
from benchmarks.summary import to_markdown

RESULT_SCHEMA = json.loads(
    (Path(cli.__file__).parent / "result.schema.json").read_text(encoding="utf-8")
)
EVENT_ID = "0b0e7c5c-3b0f-4f6e-9a53-3f5d5f0f8a11"


def test_percentiles_interpolate_between_samples():
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile([1, 2, 3, 4], 100) == 4
    assert summarize_ms([]) is None
    summary = summarize_ms([0.003, 0.001, 0.002])
    assert summary["count"] == 3
    assert summary["p50"] == 2.0
    assert summary["max"] == 3.0


@pytest.mark.parametrize("size", [11, 1024, 16_384])
def test_payload_has_the_exact_size(size):
    encoded = json.dumps(payload_of_size(size), separators=(",", ":")).encode()
    assert len(encoded) == size


# One for all tests, because every new client loads the system's certificates.
http = httpx.Client(trust_env=False)


def post(port: int, **options) -> httpx.Response:
    body = f'{{"id":"{EVENT_ID}","event_type":"test","payload":{{}}}}'.encode()
    return http.post(f"http://127.0.0.1:{port}/", content=body, **options)


def test_receiver_bounds_the_response_and_counts_duplicates():
    with running_receiver(ReceiverConfig(latency_ms=0, response_bytes=10)) as receiver:
        assert post(receiver.port).content == b"x" * 10
        assert post(receiver.port).status_code == 200
        stats = receiver.stats()
    assert (stats["ok"], stats["duplicate_successes"]) == (2, 1)
    with pytest.raises(ValueError, match="response_bytes"):
        ReceiverConfig(response_bytes=2_000_000)


def test_receiver_injects_failures_and_latency():
    with running_receiver(ReceiverConfig(latency_ms=50, error_ratio=1)) as receiver:
        started = time.monotonic()
        assert post(receiver.port).status_code == 503
        assert time.monotonic() - started >= 0.045
    limited = ReceiverConfig(latency_ms=0, rate_limit_ratio=1, retry_after_seconds=7)
    with running_receiver(limited) as receiver:
        response = post(receiver.port)
        assert (response.status_code, response.headers["Retry-After"]) == (429, "7")
    with running_receiver(ReceiverConfig(timeout_ratio=1, timeout_seconds=5)) as receiver:
        with pytest.raises(httpx.ReadTimeout):
            post(receiver.port, timeout=0.2)
        assert receiver.stats()["timed_out"] == 1


def test_receiver_repeats_the_same_outcomes():
    def outcomes():
        config = ReceiverConfig(latency_ms=0, error_ratio=0.4, rate_limit_ratio=0.2)
        with running_receiver(config) as receiver:
            return [post(receiver.port).status_code for _ in range(50)]

    first = outcomes()
    assert first == outcomes()
    assert set(first) == {200, 429, 503}


@pytest.mark.parametrize("ratios", [{"error_ratio": 1.5}, {"error_ratio": 0.7, "timeout_ratio": 0.7}])
def test_receiver_rejects_impossible_ratios(ratios):
    with pytest.raises(ValueError, match="ratios"):
        ReceiverConfig(**ratios)


class StallingSender:
    """A server that handles one event at a time and hangs on the first."""

    def __init__(self):
        self.lock = asyncio.Lock()

    async def send(self, number, started, samples):
        async with self.lock:
            await asyncio.sleep(0.3 if number == 0 else 0)
            samples.latencies.append(time.perf_counter() - started)


def test_open_loop_counts_the_wait_that_a_closed_loop_omits():
    """One stall delays everything behind it. Only the open loop shows that."""
    config = IngestionConfig(max_events=20, rate=100, connections=1)

    async def measure(loop):
        return (await loop(StallingSender(), config)).latencies

    slow_closed = [value for value in asyncio.run(measure(closed_loop)) if value > 0.1]
    slow_open = [value for value in asyncio.run(measure(open_loop)) if value > 0.1]
    assert len(slow_closed) == 1
    assert len(slow_open) >= 10


def test_settings_that_may_hold_secrets_are_rejected():
    assert parse_overrides(["DB_POOL_SIZE=10"]) == {"DB_POOL_SIZE": "10"}
    for item in ("DELIVERY_SIGNING_SECRET=x", "DATABASE_URL=x", "RELAYGRID_API_KEY=x", "nonsense"):
        with pytest.raises(BenchmarkError) as error:
            parse_overrides([item])
        assert "=x" not in str(error.value)


def test_database_must_be_local_unless_allowed():
    remote = "postgresql://user:hunter2@db.example.com/relaygrid"
    with pytest.raises(BenchmarkError) as error:
        database_url(remote, allow_remote=False)
    assert "hunter2" not in str(error.value)
    assert database_url(remote, allow_remote=True).host == "db.example.com"
    with pytest.raises(BenchmarkError, match="need PostgreSQL"):
        database_url("sqlite://", allow_remote=False)


def test_child_processes_do_not_inherit_relaygrid_settings(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://example.com")
    monkeypatch.setenv("DELIVERY_SIGNING_SECRET", "secret")
    monkeypatch.setenv("WORKER_CONCURRENCY", "99")
    url = make_url("postgresql://localhost/relaygrid")
    environment = child_environment(url, {"WORKER_CONCURRENCY": "2"})
    assert environment["WORKER_CONCURRENCY"] == "2"
    assert environment["PYTHON_DOTENV_DISABLED"] == "1"
    assert not {"OTEL_EXPORTER_OTLP_ENDPOINT", "DELIVERY_SIGNING_SECRET"} & environment.keys()


def test_worker_under_test_opens_no_health_port(monkeypatch, tmp_path):
    worker = importlib.import_module("app.worker.main")
    servers = []
    monkeypatch.setattr(worker, "WORKER_HEALTH_PORT", worker.WORKER_HEALTH_PORT)
    monkeypatch.setattr(worker, "run_worker", lambda: servers.append(worker.start_worker_health_server()))
    monkeypatch.setattr(probe, "on_stdin", lambda *_: None)

    probe.run_worker(SimpleNamespace(reset=None), tmp_path / "ready")

    assert servers == [None]


def test_only_benchmark_events_can_be_deleted():
    with pytest.raises(ValueError, match="benchmark"):
        delete_events(None, "")


@pytest.fixture
def server_url():
    configured = os.getenv("TEST_DATABASE_URL")
    if not configured:
        pytest.skip("TEST_DATABASE_URL is not set")
    return make_url(configured)


def check_report(report: dict, url) -> None:
    Draft202012Validator(RESULT_SCHEMA).validate(report)
    written = json.dumps(report)
    assert str(url.port) not in json.dumps(report["config"])
    assert "postgresql://" not in written and "search_path" not in written


def run_cli(arguments, server_url, tmp_path, monkeypatch) -> dict:
    """Runs a benchmark, and checks its JSON and that it leaves nothing behind."""
    url = server_url.render_as_string(hide_password=False)
    monkeypatch.setenv("BENCHMARK_DATABASE_URL", url)
    with connect(server_url) as connection:
        before = leftovers(connection)
        assert cli.main([*arguments, "--output", str(tmp_path)]) == 0
        assert leftovers(connection) == before
    (path,) = tmp_path.glob("*.json")
    report = cli.read_report(path)
    check_report(report, server_url)
    assert path.with_suffix(".md").read_text(encoding="utf-8") == to_markdown(report)
    assert "(+0%)" not in to_markdown(report, report)
    return report


@pytest.mark.postgres
def test_ingestion_smoke(server_url, tmp_path, monkeypatch):
    arguments = ["ingest", "--events", "50", "--payload-bytes", "1024", "--rate", "100"]
    report = run_cli(arguments, server_url, tmp_path, monkeypatch)
    assert [result["mode"] for result in report["results"]] == ["closed-loop", "open-loop"]
    for result in report["results"]:
        assert (result["events_accepted"], result["errors"]) == (50, {})
        # Two per event: one until the commit, one to read the row back. The warm-up
        # requests are not in it.
        assert 50 <= result["db_pool"]["checkout_wait_ms"]["count"] <= 100
        assert result["rss_bytes"]["peak"] > 0


@pytest.mark.postgres
def test_delivery_smoke_with_failures(server_url, tmp_path, monkeypatch):
    arguments = [
        "deliver", "--events", "50", "--history-rows", "200", "--concurrency", "8",
        "--rate", "50", "--latency-ms", "5", "--error-ratio", "0.2", "--timeout-ratio", "0.05",
        "--timeout-seconds", "1", "--set", "DELIVERY_TIMEOUT_SECONDS=0.5",
        "--set", "RETRY_BACKOFF_BASE_SECONDS=0.1", "--set", "WORKER_POLL_INTERVAL=0.1",
        "--set", "MAX_DELIVERY_ATTEMPTS=20",
    ]  # fmt: skip
    report = run_cli(arguments, server_url, tmp_path, monkeypatch)
    assert [result["load"] for result in report["results"]] == ["backlog", "paced"]
    for result in report["results"]:
        assert result["completed"]
        assert (result["events_delivered"], result["events_failed"]) == (50, 0)
        assert result["retries"] == result["attempts"] - 50 > 0
        assert result["receiver"]["requests"] == result["attempts"]
        assert result["receiver"]["timed_out"] > 0
        assert result["claim_query_ms"]["with_rows"]["count"] > 0
        assert 0 < result["db_pool"]["peak_checked_out"] <= 15


@pytest.mark.postgres
def test_temporary_schema_is_dropped_after_an_error(server_url):
    with connect(server_url) as connection:
        before = leftovers(connection)
        with pytest.raises(RuntimeError, match="interrupted"):
            with temporary_schema(server_url) as scoped:
                with connect(scoped) as inside:
                    assert inside.execute("SELECT count(*) FROM events").fetchone() == (0,)
                raise RuntimeError("interrupted")
        assert leftovers(connection) == before
