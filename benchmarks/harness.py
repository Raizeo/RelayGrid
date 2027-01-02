"""What both runners share: an isolated schema, child processes, and result files."""

import json
import os
import platform
import random
import re
import socket
import string
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from sqlalchemy.engine import URL, make_url

REPOSITORY = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = Path(__file__).resolve().parent / "results"
SCHEMA_VERSION = 1
# Everything a benchmark writes to a database starts with one of these.
SCHEMA_PREFIX = "relaygrid_bench_"
EVENT_TYPE_PREFIX = "relaygrid.benchmark."
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
# Left over from the shell or .env, these would change what is measured.
INHERITED_SETTINGS = re.compile(
    r"^(OTEL_|RELAYGRID_|DATABASE_|DB_|DELIVERY_|WORKER_|RETRY_|EVENT_RETENTION_|QUEUE_METRICS_"
    r"|PROCESSING_LEASE|MAX_DELIVERY|MAX_EVENT|METRICS_|LOG_LEVEL|ALLOW_INSECURE)"
)
SETTING_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
SENSITIVE_SETTING = re.compile(r"URL|HOST|SECRET|KEY|PASSWORD|TOKEN|HEADER|ENDPOINT|USER")


class BenchmarkError(RuntimeError):
    """A problem to show without a traceback."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_run_id() -> str:
    return uuid4().hex[:12]


def text_of_size(size: int, seed: int = 71) -> str:
    """Repeatable random text. PostgreSQL would compress a repeated character away."""
    return "".join(random.Random(seed).choices(string.ascii_letters + string.digits, k=size))


def payload_of_size(size: int) -> dict[str, str]:
    """A JSON object that is exactly `size` bytes long in its compact form."""
    overhead = len('{"data":""}')
    if size < overhead:
        raise BenchmarkError(f"a payload needs at least {overhead} bytes")
    return {"data": text_of_size(size - overhead)}


def parse_overrides(items: list[str]) -> dict[str, str]:
    """Validates NAME=VALUE settings. They end up in the result file, so no secrets."""
    overrides = {}
    for item in items:
        name, separator, value = item.partition("=")
        if not separator or not SETTING_NAME.match(name):
            raise BenchmarkError(f"--set needs NAME=VALUE, not {item!r}")
        if SENSITIVE_SETTING.search(name):
            raise BenchmarkError(f"{name} may hold a secret or an address and cannot be set")
        overrides[name] = value
    return overrides


def database_url(value: str | None, allow_remote: bool) -> URL:
    raw = value or os.getenv("BENCHMARK_DATABASE_URL")
    if not raw:
        raise BenchmarkError("set BENCHMARK_DATABASE_URL or pass --database-url")
    try:
        url = make_url(raw)
    except Exception:
        # The original message can quote the URL with its password.
        raise BenchmarkError("the database URL is not valid") from None
    if url.get_backend_name() not in ("postgresql", "postgres"):
        raise BenchmarkError("the benchmarks need PostgreSQL")
    if url.host not in LOOPBACK_HOSTS and not allow_remote:
        raise BenchmarkError("the database is not on this machine; see --allow-remote-database")
    return url


def connect(url: URL) -> psycopg.Connection:
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    try:
        return psycopg.connect(dsn, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError as error:
        raise BenchmarkError(f"cannot connect to PostgreSQL: {error}") from None


def child_environment(url: URL, settings: dict[str, str]) -> dict[str, str]:
    """The shell's environment without RelayGrid settings, plus the ones of this run."""
    environment = {
        name: value for name, value in os.environ.items() if not INHERITED_SETTINGS.match(name)
    }
    return environment | {
        "PYTHON_DOTENV_DISABLED": "1",
        "PYTHONUNBUFFERED": "1",
        "DATABASE_URL": url.set(drivername="postgresql+psycopg").render_as_string(
            hide_password=False
        ),
        "RELAYGRID_AUTH_DISABLED": "true",
        **settings,
    }


@contextmanager
def temporary_schema(url: URL) -> Iterator[URL]:
    """A migrated schema of its own, dropped afterwards. Other rows are never touched."""
    schema = f"{SCHEMA_PREFIX}{new_run_id()}"
    name = sql.Identifier(schema)
    options = f"{url.query.get('options', '')} -csearch_path={schema}".strip()
    scoped = url.update_query_dict({"options": options})
    with connect(url) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(name))
    try:
        migration = subprocess.run(
            [sys.executable, "-m", "app.db.migrate"],
            cwd=REPOSITORY,
            env=child_environment(scoped, {}),
            capture_output=True,
            text=True,
        )
        if migration.returncode:
            raise BenchmarkError(f"the migrations failed:\n{migration.stderr[-2000:]}")
        yield scoped
    finally:
        with connect(url) as connection:
            connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(name))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ProbedProcess:
    """The API or the worker, running under benchmarks.probe."""

    def __init__(self, role: str, url: URL, settings: dict[str, str], *arguments: str) -> None:
        self.role = role
        self._directory = tempfile.TemporaryDirectory(prefix="relaygrid-bench-")
        self._report = Path(self._directory.name) / "report.json"
        self._log_path = Path(self._directory.name) / "process.log"
        self._log = self._log_path.open("wb")
        self._ready = Path(self._directory.name) / "ready"
        if role == "worker":
            arguments = (str(self._ready),)
        self._process = subprocess.Popen(
            [sys.executable, "-m", "benchmarks.probe", role, str(self._report), *arguments],
            cwd=REPOSITORY,
            env=child_environment(url, settings),
            stdin=subprocess.PIPE,
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )

    def _log_tail(self) -> str:
        return self._log_path.read_text(encoding="utf-8", errors="replace")[-2000:]

    def check(self) -> None:
        if self._process.poll() is not None:
            raise BenchmarkError(f"the {self.role} stopped early:\n{self._log_tail()}")

    def has_started(self) -> bool:
        """Whether the worker is about to poll. Ask the API for /ready instead."""
        return self._ready.exists()

    def reset_measurements(self) -> None:
        """Forget what was recorded so far, such as the warm-up."""
        self._process.stdin.write(b"\n")
        self._process.stdin.flush()

    def stop(self) -> dict:
        """Stop the process and return what it measured."""
        self._process.stdin.close()
        try:
            self._process.wait(60)
        except subprocess.TimeoutExpired:
            raise BenchmarkError(f"the {self.role} did not stop within 60 seconds") from None
        if not self._report.exists():
            raise BenchmarkError(f"the {self.role} wrote no measurements:\n{self._log_tail()}")
        return json.loads(self._report.read_text(encoding="utf-8"))

    def __enter__(self) -> "ProbedProcess":
        return self

    def __exit__(self, *_exception: object) -> None:
        if self._process.poll() is None:
            self._process.kill()
            self._process.wait()
        self._log.close()
        self._directory.cleanup()


def wait_for(condition, process: ProbedProcess, what: str, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        process.check()
        if time.monotonic() > deadline:
            raise BenchmarkError(f"{what} took longer than {timeout:g} seconds")
        time.sleep(0.05)


def _cpu_model() -> str:
    try:
        if sys.platform == "linux":
            for line in Path("/proc/cpuinfo").read_text().splitlines():
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
        if sys.platform == "darwin":
            command = ["sysctl", "-n", "machdep.cpu.brand_string"]
            return subprocess.run(command, capture_output=True, text=True).stdout.strip()
        if sys.platform == "win32":
            import winreg

            path = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                return winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine()


def _memory_bytes() -> int | None:
    if sys.platform != "win32":
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    import ctypes

    kilobytes = ctypes.c_ulonglong()
    if not ctypes.WinDLL("kernel32").GetPhysicallyInstalledSystemMemory(ctypes.byref(kilobytes)):
        return None
    return kilobytes.value * 1024


def _git(*arguments: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", *arguments], cwd=REPOSITORY, capture_output=True, text=True
        )
    except OSError:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def describe_environment(url: URL) -> dict:
    """What is needed to compare two results. No host names, users, or addresses."""
    names = (
        "server_version",
        "shared_buffers",
        "max_connections",
        "synchronous_commit",
        "fsync",
    )
    with connect(url) as connection:
        settings = {name: connection.execute(f"SHOW {name}").fetchone()[0] for name in names}
    changes = _git("status", "--porcelain", "--untracked-files=no")
    return {
        "os": f"{platform.system()} {platform.release()}",
        "architecture": platform.machine(),
        "cpu": _cpu_model(),
        "logical_cpus": os.cpu_count(),
        "memory_bytes": _memory_bytes(),
        "python": platform.python_version(),
        "postgresql": settings,
        "git_commit": _git("rev-parse", "HEAD"),
        "git_dirty": None if changes is None else bool(changes),
    }


def make_report(
    benchmark: str, run_id: str, started_at: str, url: URL, config: dict, results: list[dict]
) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "benchmark": benchmark,
        "run_id": run_id,
        "started_at": started_at,
        "finished_at": utc_now(),
        "environment": describe_environment(url),
        "config": config,
        "results": results,
    }


def leftovers(connection: psycopg.Connection) -> tuple[list[str], int]:
    """Schemas and rows that a killed run could not remove."""
    schemas = connection.execute(
        "SELECT nspname FROM pg_namespace WHERE nspname ~ %s ORDER BY nspname",
        (f"^{SCHEMA_PREFIX}[0-9a-f]{{12}}$",),
    ).fetchall()
    rows = 0
    if connection.execute("SELECT to_regclass('events')").fetchone()[0]:
        rows = connection.execute(
            "SELECT count(*) FROM events WHERE starts_with(event_type, %s)", (EVENT_TYPE_PREFIX,)
        ).fetchone()[0]
    return [row[0] for row in schemas], rows


def delete_events(connection: psycopg.Connection, event_type_prefix: str) -> int:
    """Delete synthetic events in small transactions. Their attempts cascade."""
    if not event_type_prefix.startswith(EVENT_TYPE_PREFIX):
        raise ValueError("only benchmark events may be deleted")
    deleted = 0
    while batch := connection.execute(
        "DELETE FROM events WHERE id IN "
        "(SELECT id FROM events WHERE starts_with(event_type, %s) LIMIT 5000)",
        (event_type_prefix,),
    ).rowcount:
        deleted += batch
    return deleted
