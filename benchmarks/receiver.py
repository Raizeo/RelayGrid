"""A mock webhook receiver with injected latency, failures, and timeouts.

It uses only the standard library and keeps connections alive, so it costs little
next to the worker that is being measured.
"""

import asyncio
import random
import re
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

MAX_RESPONSE_BYTES = 1_048_576
MAX_REQUEST_BYTES = 16_777_216
REASONS = {200: "OK", 429: "Too Many Requests", 503: "Service Unavailable"}
# The worker always sends the event ID first, so the payload need not be parsed.
EVENT_ID = re.compile(rb'^\{"id":"([0-9a-f-]{36})"')


@dataclass(frozen=True)
class ReceiverConfig:
    latency_ms: float = 20.0
    latency_jitter_ms: float = 0.0
    error_ratio: float = 0.0
    rate_limit_ratio: float = 0.0
    timeout_ratio: float = 0.0
    # Must be longer than the DELIVERY_TIMEOUT_SECONDS of the worker.
    timeout_seconds: float = 3.0
    retry_after_seconds: int = 1
    response_bytes: int = 64
    seed: int = 71

    def __post_init__(self) -> None:
        ratios = (self.error_ratio, self.rate_limit_ratio, self.timeout_ratio)
        if any(not 0 <= ratio <= 1 for ratio in ratios) or sum(ratios) > 1:
            raise ValueError("failure ratios must be between 0 and 1 and add up to at most 1")
        if not 0 <= self.response_bytes <= MAX_RESPONSE_BYTES:
            raise ValueError(f"response_bytes must be between 0 and {MAX_RESPONSE_BYTES}")
        if min(self.latency_ms, self.latency_jitter_ms, self.timeout_seconds) < 0:
            raise ValueError("latencies must not be negative")
        if self.retry_after_seconds < 0:
            raise ValueError("retry_after_seconds must not be negative")


class MockReceiver:
    def __init__(self, config: ReceiverConfig) -> None:
        self.config = config
        self.port = 0
        self._random = random.Random(config.seed)
        self._body = b"x" * config.response_bytes
        self._outcomes: Counter[str] = Counter()
        self._accepted: Counter[bytes] = Counter()
        self._in_flight = 0
        self._peak_in_flight = 0
        self._connections: set[asyncio.Task] = set()

    def stats(self) -> dict[str, int]:
        return {
            "requests": sum(self._outcomes.values()),
            "ok": self._outcomes["ok"],
            "error_503": self._outcomes["error"],
            "rate_limited_429": self._outcomes["rate_limited"],
            "timed_out": self._outcomes["timeout"],
            "duplicate_successes": sum(count - 1 for count in self._accepted.values()),
            "peak_in_flight": self._peak_in_flight,
        }

    def _next_outcome(self) -> str:
        """Seeded, so the n-th request of every run gets the same outcome."""
        draw = self._random.random()
        for outcome, ratio in (
            ("error", self.config.error_ratio),
            ("rate_limited", self.config.rate_limit_ratio),
            ("timeout", self.config.timeout_ratio),
        ):
            if draw < ratio:
                return outcome
            draw -= ratio
        return "ok"

    async def _respond(self, body: bytes, writer: asyncio.StreamWriter) -> bool:
        """Answer one request. Returns whether the connection stays open."""
        config = self.config
        outcome = self._next_outcome()
        delay = (config.latency_ms + self._random.random() * config.latency_jitter_ms) / 1000
        self._outcomes[outcome] += 1
        if outcome == "timeout":
            # Say nothing for longer than the client waits, then hang up.
            await asyncio.sleep(config.timeout_seconds)
            return False
        if delay:
            await asyncio.sleep(delay)
        status = {"ok": 200, "error": 503, "rate_limited": 429}[outcome]
        if outcome == "ok" and (match := EVENT_ID.match(body)):
            self._accepted[match[1]] += 1
        head = f"HTTP/1.1 {status} {REASONS[status]}\r\nContent-Length: {len(self._body)}\r\n"
        if outcome == "rate_limited":
            head += f"Retry-After: {config.retry_after_seconds}\r\n"
        writer.write(head.encode() + b"\r\n" + self._body)
        await writer.drain()
        return True

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._connections.add(task)
        try:
            keep_open = True
            while keep_open:
                head = (await reader.readuntil(b"\r\n\r\n")).lower()
                length = re.search(rb"\r\ncontent-length: *(\d+)", head)
                size = int(length[1]) if length else 0
                if size > MAX_REQUEST_BYTES:
                    return
                body = await reader.readexactly(size)
                self._in_flight += 1
                self._peak_in_flight = max(self._peak_in_flight, self._in_flight)
                try:
                    keep_open = await self._respond(body, writer)
                finally:
                    self._in_flight -= 1
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            pass  # The client hung up, which is what it does after a timeout.
        except asyncio.CancelledError:
            pass  # The receiver is stopping.
        finally:
            self._connections.discard(task)
            writer.close()

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> asyncio.Server:
        server = await asyncio.start_server(self._serve, host, port, backlog=1024)
        self.port = server.sockets[0].getsockname()[1]
        return server

    async def stop(self, server: asyncio.Server) -> None:
        server.close()
        connections = list(self._connections)
        for task in connections:
            task.cancel()
        await asyncio.gather(*connections, return_exceptions=True)

    async def serve_until(
        self, stop: asyncio.Event, started: threading.Event, host: str, port: int
    ) -> None:
        server = await self.start(host, port)
        started.set()
        await stop.wait()
        await self.stop(server)


@contextmanager
def running_receiver(config: ReceiverConfig) -> Iterator[MockReceiver]:
    """Run a receiver on a free loopback port in a background thread."""
    receiver = MockReceiver(config)
    loop = asyncio.new_event_loop()
    stop, started = asyncio.Event(), threading.Event()

    def run() -> None:
        try:
            loop.run_until_complete(receiver.serve_until(stop, started, "127.0.0.1", 0))
        finally:
            loop.close()

    thread = threading.Thread(target=run, name="mock-receiver", daemon=True)
    thread.start()
    if not started.wait(10):
        raise RuntimeError("the mock receiver did not start")
    try:
        yield receiver
    finally:
        loop.call_soon_threadsafe(stop.set)
        thread.join(10)


async def serve_forever(config: ReceiverConfig, host: str, port: int) -> None:
    """Run in the foreground, for a worker that was started by hand."""
    receiver = MockReceiver(config)
    server = await receiver.start(host, port)
    print(f"Mock receiver on http://{host}:{receiver.port}/ (Ctrl+C stops it)", flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await receiver.stop(server)
        print(receiver.stats())
