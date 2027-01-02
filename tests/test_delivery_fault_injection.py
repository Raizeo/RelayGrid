"""Deliveries to receivers that break HTTP on a real socket.

Every receiver here listens on a free loopback port and speaks raw bytes, so the
worker runs with its real client, transport and connection pool.
"""

import gzip
import socket
import struct
import sys
import threading
import time
import tracemalloc
from collections import namedtuple

import pytest
from sqlalchemy import select

from app.db.models import DeliveryAttempt, Event
from app.delivery.network_policy import NetworkPolicy, PinnedNetworkBackend
from app.worker import main as worker

TIMEOUT = 0.2
# How late a busy machine may be. Far less than the faults would take unbounded.
SLACK = 1.5
MAX_RESPONSE_BYTES = 64 * 1024
OK = b"HTTP/1.1 200 OK\r\n"
UNAVAILABLE = b"HTTP/1.1 503 Service Unavailable\r\n"
# Closing a socket that lingers for zero seconds sends a reset.
LINGER = struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0)

Result = namedtuple("Result", "status error_code response_status event_status event_error_code elapsed")


class Receiver:
    """Serves one scripted connection after another, in a single thread."""

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.requests = []
        self.hung_up = threading.Event()
        self.failures = []
        self._closing = threading.Event()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(0.05)
        self.port = self._listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/webhook"
        self._thread = threading.Thread(target=self._serve, name="fault-receiver")

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._closing.set()
        self._thread.join(timeout=5)
        self._listener.close()
        assert not self._thread.is_alive(), "the receiver thread did not stop"
        assert self.failures == []

    def _serve(self):
        while not self._closing.is_set():
            try:
                connection, _ = self._listener.accept()
            except TimeoutError:
                continue
            with connection:
                connection.settimeout(2)
                try:
                    self.requests.append(read_request(connection))
                    script = self.scripts.pop(0) if self.scripts else respond(OK + b"Content-Length: 0\r\n\r\n")
                    script(self, connection)
                except Exception as exc:
                    self.failures.append(repr(exc))


def read_request(connection):
    data = b""
    while b"\r\n\r\n" not in data:
        data += connection.recv(65536)
    head, body = data.split(b"\r\n\r\n", 1)
    length = next(int(line[15:]) for line in head.lower().split(b"\r\n") if line.startswith(b"content-length:"))
    while len(body) < length:
        body += connection.recv(65536)
    return head, body


def wait_for_hang_up(receiver, connection):
    """Set hung_up when the worker closes its side, while the client is still open."""
    try:
        while connection.recv(65536):
            pass
    except TimeoutError:
        return
    except OSError:
        pass
    receiver.hung_up.set()


def respond(data):
    """Send these bytes and end the connection."""

    def script(receiver, connection):
        connection.sendall(data)
        connection.shutdown(socket.SHUT_WR)
        wait_for_hang_up(receiver, connection)

    return script


def stall(data):
    """Send these bytes, then nothing, and keep the connection open."""

    def script(receiver, connection):
        connection.sendall(data)
        wait_for_hang_up(receiver, connection)

    return script


def reset(data):
    """Send these bytes, let them arrive, and cut the connection with a TCP RST."""

    def script(receiver, connection):
        if data:
            connection.sendall(data)
            time.sleep(0.05)
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER)
        connection.close()
        receiver.hung_up.set()

    return script


def endless(head, chunk):
    """Send the same bytes over and over, as fast as they are taken."""

    def script(receiver, connection):
        connection.sendall(head)
        give_up = time.monotonic() + 3
        try:
            while time.monotonic() < give_up:
                connection.sendall(chunk)
        except TimeoutError:
            return
        except OSError:
            receiver.hung_up.set()

    return script


def trickle(head, drip, seconds):
    """Send a few bytes at a time, each of them well within the timeout."""

    def script(receiver, connection):
        connection.sendall(head)
        give_up = time.monotonic() + seconds
        try:
            while time.monotonic() < give_up:
                connection.sendall(drip)
                time.sleep(TIMEOUT / 6)
        except OSError:
            receiver.hung_up.set()

    return script


@pytest.fixture(autouse=True)
def no_leaked_threads():
    before = set(threading.enumerate())
    yield
    assert set(threading.enumerate()) <= before


@pytest.fixture
def connections(monkeypatch):
    """Every address that the worker tries to connect to."""
    tried = []
    connect_tcp = PinnedNetworkBackend.connect_tcp

    def record(self, host, port, *args, **kwargs):
        tried.append((host, port))
        return connect_tcp(self, host, port, *args, **kwargs)

    monkeypatch.setattr(PinnedNetworkBackend, "connect_tcp", record)
    return tried


@pytest.fixture(scope="module")
def client():
    """One client for all of them, the way the worker shares one between deliveries."""
    # All of loopback is allowed, so nothing below is refused by the address alone.
    policy = NetworkPolicy(allow_insecure_http=True, allowed_hosts=["127.0.0.0/8"])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(worker, "DELIVERY_TIMEOUT", TIMEOUT)
        patch.setattr(worker, "DELIVERY_MAX_RESPONSE_BYTES", MAX_RESPONSE_BYTES)
        with worker.build_delivery_client(policy) as delivery_client:
            yield delivery_client


@pytest.fixture
def deliver(sqlite, client, monkeypatch):
    """Send a new event to the receiver, and return what was stored about it.

    SQLite is enough, because these tests are about the wire. test_worker.py covers
    what is stored on both databases.
    """

    def run(receiver):
        monkeypatch.setattr(worker, "DELIVERY_URL", receiver.url)
        with sqlite() as db:
            event = Event(event_type="test.event", payload={"value": 1})
            db.add(event)
            db.commit()
            event_id = event.id
        (claimed,) = worker.claim_events()
        assert claimed[0] == event_id
        started = time.monotonic()
        worker.deliver_event(*claimed, client=client)
        elapsed = time.monotonic() - started
        with sqlite() as db:
            event = db.get(Event, event_id)
            attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
            return Result(
                attempt.status,
                attempt.error_code,
                attempt.response_status,
                event.status,
                event.error_code,
                elapsed,
            )

    return run


def assert_recovers(receiver, deliver):
    """The same client delivers the next event to the same receiver on a new connection."""
    seen = len(receiver.requests)
    result = deliver(receiver)
    assert (result.status, result.response_status) == ("delivered", 200)
    assert len(receiver.requests) == seen + 1


DELIVERED = ("delivered", None, 200, "delivered", None)
READ_TIMEOUT = ("retry_scheduled", "read_timeout", None, "retry_scheduled", "read_timeout")
NETWORK_ERROR = ("retry_scheduled", "network_error", None, "retry_scheduled", "network_error")
SERVER_ERROR = ("retry_scheduled", "http_5xx_server", 503, "retry_scheduled", "http_5xx_server")


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        pytest.param(b"", READ_TIMEOUT, id="nothing at all"),
        pytest.param(b"HTTP/1.1 20", READ_TIMEOUT, id="half a status line"),
        pytest.param(OK + b"Content-Le", READ_TIMEOUT, id="half a header"),
        # The status has arrived, so it decides. A slow body can't change it.
        pytest.param(OK + b"Content-Length: 1000\r\n\r\nslow", DELIVERED, id="half a body"),
        pytest.param(OK + b"Transfer-Encoding: chunked\r\n\r\n4\r\nsl", DELIVERED, id="half a chunk"),
        pytest.param(UNAVAILABLE + b"Content-Length: 1000\r\n\r\nslow", SERVER_ERROR, id="half an error body"),
    ],
)
def test_receiver_that_stops_sending_is_left_after_the_timeout(deliver, sent, expected):
    with Receiver(stall(sent)) as receiver:
        result = deliver(receiver)
        assert result[:5] == expected
        assert TIMEOUT * 0.9 <= result.elapsed < TIMEOUT + SLACK
        assert receiver.hung_up.wait(1), "the worker kept the connection open"
        assert_recovers(receiver, deliver)


@pytest.mark.xfail(
    strict=True,
    reason="DELIVERY_TIMEOUT_SECONDS limits each read and not the whole attempt, so a receiver "
    "that sends a little at a time can hold a worker thread for as long as it likes",
)
@pytest.mark.parametrize(
    ("head", "drip"),
    [
        pytest.param(OK, b"X-Drip: 1\r\n", id="headers"),
        pytest.param(OK + b"Content-Length: 1000\r\n\r\n", b"x", id="body"),
    ],
)
def test_trickling_receiver_is_left_after_the_timeout(deliver, head, drip):
    with Receiver(trickle(head, drip, seconds=TIMEOUT * 3)) as receiver:
        result = deliver(receiver)
    assert result.elapsed < TIMEOUT * 2


def peak_memory_of(action):
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        result = action()
        return result, tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()


def test_endless_chunked_response_is_cut_at_the_limit(deliver):
    chunk = b"10000\r\n" + b"x" * 0x10000 + b"\r\n"
    script = endless(OK + b"Transfer-Encoding: chunked\r\n\r\n", chunk)
    with Receiver(script) as receiver:
        result, peak = peak_memory_of(lambda: deliver(receiver))
        assert result[:5] == DELIVERED
        assert result.elapsed < SLACK
        assert receiver.hung_up.wait(1), "the worker kept the connection open"
        assert peak < 2 * 1024 * 1024
        assert_recovers(receiver, deliver)


def test_endless_headers_are_cut(deliver):
    with Receiver(endless(OK, b"X-Filler: " + b"x" * 1000 + b"\r\n")) as receiver:
        result, peak = peak_memory_of(lambda: deliver(receiver))
        assert result[:5] == NETWORK_ERROR
        assert result.elapsed < SLACK
        assert receiver.hung_up.wait(1), "the worker kept the connection open"
        assert peak < 2 * 1024 * 1024
        assert_recovers(receiver, deliver)


@pytest.mark.parametrize("end", [respond, reset], ids=["closed", "reset"])
@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        pytest.param(b"", NETWORK_ERROR, id="before the response"),
        pytest.param(OK + b"Content-Le", NETWORK_ERROR, id="in the headers"),
        pytest.param(OK + b"Content-Length: 1000\r\n\r\npart", DELIVERED, id="in the body"),
        pytest.param(OK + b"Transfer-Encoding: chunked\r\n\r\nff\r\npart", DELIVERED, id="in a chunk"),
        pytest.param(UNAVAILABLE + b"Content-Length: 1000\r\n\r\npart", SERVER_ERROR, id="in an error body"),
    ],
)
def test_lost_connection_only_matters_before_the_status(deliver, end, sent, expected):
    with Receiver(end(sent)) as receiver:
        result = deliver(receiver)
        assert result[:5] == expected
        assert result.elapsed < SLACK
        assert receiver.hung_up.wait(1), "the worker kept the connection open"
        assert_recovers(receiver, deliver)


@pytest.mark.parametrize(
    "sent",
    [
        pytest.param(b"\x00\xff\xfe\x16\x03\x01 not http\r\n\r\n", id="binary"),
        pytest.param(b"SSH-2.0-OpenSSH_9.6\r\n\r\n", id="another protocol"),
        pytest.param(b"HTTP/1.1 twohundred OK\r\n\r\n", id="status that is no number"),
        pytest.param(b"HTTP/1.1 2000 OK\r\n\r\n", id="status with four digits"),
        pytest.param(OK + b"no colon here\r\n\r\n", id="header without a colon"),
        pytest.param(OK + b"Content-Length: 1\r\nContent-Length: 2\r\n\r\nab", id="two lengths"),
        pytest.param(OK + b"Content-Length: -1\r\n\r\n", id="negative length"),
    ],
)
def test_malformed_response_is_a_network_error(deliver, sent):
    with Receiver(respond(sent)) as receiver:
        result = deliver(receiver)
        assert result[:5] == NETWORK_ERROR
        assert result.elapsed < SLACK
        assert receiver.hung_up.wait(1), "the worker kept the connection open"
        assert_recovers(receiver, deliver)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("target", ["metadata", "loopback"])
def test_redirect_is_never_followed(deliver, connections, status, target):
    with Receiver() as internal:
        location = {
            "metadata": "http://169.254.169.254/latest/meta-data/",
            "loopback": internal.url,
        }[target]
        head = f"HTTP/1.1 {status} Moved\r\nLocation: {location}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        with Receiver(respond(head.encode())) as receiver:
            result = deliver(receiver)
            assert result[:5] == ("failed", "http_3xx_redirect", status, "failed", "http_3xx_redirect")
            assert len(receiver.requests) == 1
            assert connections == [("127.0.0.1", receiver.port)]
        assert internal.requests == []


@pytest.fixture(scope="module")
def bomb():
    """32 MB of zeros in about 32 KB, which is below the response limit."""
    packed = gzip.compress(bytes(32 * 1024 * 1024))
    assert len(packed) < MAX_RESPONSE_BYTES
    return packed


@pytest.mark.parametrize("valid", [True, False], ids=["bomb", "not really gzip"])
def test_compressed_response_is_never_unpacked(deliver, bomb, valid):
    body = bomb if valid else b"\x1f\x8b" + b"x" * 1000
    head = OK + f"Content-Encoding: gzip\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
    with Receiver(respond(head + body)) as receiver:
        result, peak = peak_memory_of(lambda: deliver(receiver))
        assert result[:5] == DELIVERED
        assert peak < 2 * 1024 * 1024
        assert_recovers(receiver, deliver)
