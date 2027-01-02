"""Runs the real API or worker in this process and measures it from the inside.

Started by the runners, not by hand: `python -m benchmarks.probe worker REPORT READY`.
It stops when its stdin closes, which also works on Windows and when the runner
dies, and then writes its measurements to the REPORT file.
"""

import json
import os
import sys
import threading
import time
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from benchmarks.stats import summarize_ms


def rss_bytes() -> tuple[int | None, int | None]:
    """Current and peak resident memory of this process."""
    if sys.platform == "linux":
        # Not getrusage: its peak can include the parent's memory from before exec.
        status = Path("/proc/self/status").read_text()
        fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
        return tuple(int(fields[name].split()[0]) * 1024 for name in ("VmRSS", "VmHWM"))
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_size_t)
                for name in (
                    "PeakWorkingSetSize",
                    "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage",
                    "QuotaNonPagedPoolUsage",
                    "PagefileUsage",
                    "PeakPagefileUsage",
                )
            ]

        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        query = kernel32.K32GetProcessMemoryInfo
        query.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        counters = Counters(cb=ctypes.sizeof(Counters))
        if not query(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return None, None
        return counters.WorkingSetSize, counters.PeakWorkingSetSize
    if sys.platform == "darwin":
        import resource

        return None, resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return None, None


class DatabaseProbe:
    """Records pool checkouts and the claim query of a SQLAlchemy engine."""

    def __init__(self, engine) -> None:
        self._pool = engine.pool
        self._connect = engine.pool.connect
        self._lock = threading.Lock()
        self.waits: list[float] = []
        self.timeouts = 0
        self.peak_checked_out = 0
        self.claims: dict[str, list[float]] = {"with_rows": [], "empty": []}
        engine.pool.connect = self._timed_connect
        event.listen(engine, "before_cursor_execute", self._before_query)
        event.listen(engine, "after_cursor_execute", self._after_query)

    def _timed_connect(self):
        """Time from asking for a connection to having one, pre-ping included."""
        started = time.perf_counter()
        try:
            connection = self._connect()
        except PoolTimeoutError:
            with self._lock:
                self.timeouts += 1
            raise
        elapsed = time.perf_counter() - started
        with self._lock:
            self.waits.append(elapsed)
            self.peak_checked_out = max(self.peak_checked_out, self._pool.checkedout())
        return connection

    def _before_query(self, _connection, _cursor, _statement, _parameters, context, _many):
        context.benchmark_started = time.perf_counter()

    def _after_query(self, _connection, cursor, statement, _parameters, context, _many):
        # Retention, the other user of SKIP LOCKED, is turned off in a benchmark.
        if "SKIP LOCKED" in statement:
            elapsed = time.perf_counter() - context.benchmark_started
            self.claims["with_rows" if cursor.rowcount else "empty"].append(elapsed)

    def reset(self) -> None:
        with self._lock:
            self.waits.clear()
            self.timeouts = 0
            self.peak_checked_out = self._pool.checkedout()
        for samples in self.claims.values():
            samples.clear()

    def report(self) -> dict:
        from app.settings import get_settings

        return {
            "db_pool": {
                "size": self._pool.size(),
                "max_overflow": get_settings().database.max_overflow,
                "peak_checked_out": self.peak_checked_out,
                "checkout_timeouts": self.timeouts,
                "checkout_wait_ms": summarize_ms(self.waits),
            },
            "claim_query_ms": {name: summarize_ms(values) for name, values in self.claims.items()},
        }


def on_stdin(line_received, closed) -> None:
    """Call back for each line on stdin and once when it closes."""

    def read() -> None:
        # Unbuffered: a thread inside sys.stdin can block the exit of Python.
        while data := os.read(0, 64):
            for _ in range(data.count(b"\n")):
                line_received()
        closed()

    threading.Thread(target=read, daemon=True).start()


def run_worker(database: DatabaseProbe, ready_file: Path) -> None:
    from app.worker import main as worker

    # No setting turns the health server off, and another worker may use its port.
    worker.WORKER_HEALTH_PORT = 0
    on_stdin(database.reset, worker.stopping.set)
    ready_file.touch()
    worker.run_worker()


def run_api(database: DatabaseProbe, port: int) -> None:
    import uvicorn

    server = uvicorn.Server(uvicorn.Config("app.receiver.main:app", port=port))

    def stop() -> None:
        server.should_exit = True

    on_stdin(database.reset, stop)
    server.run()


def main(arguments: list[str]) -> None:
    role, report_file = arguments[:2]
    if role == "worker":
        import app.worker.main  # noqa: F401  Loaded before the memory baseline.
    else:
        import app.receiver.main  # noqa: F401
    from app.db.database import engine

    database = DatabaseProbe(engine)
    started, _ = rss_bytes()
    if role == "worker":
        run_worker(database, Path(arguments[2]))
    else:
        run_api(database, int(arguments[2]))
    _, peak = rss_bytes()
    report = database.report() | {"rss_bytes": {"start": started, "peak": peak}}
    Path(report_file).write_text(json.dumps(report), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1:])
