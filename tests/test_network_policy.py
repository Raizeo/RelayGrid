import http.server
import ipaddress
import logging
import socket
import threading
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app.db.models import DeliveryAttempt, Event
from app.delivery.network_policy import (
    NetworkPolicy,
    PinnedNetworkBackend,
    SSRFBlockedError,
    SSRFProtectedTransport,
    is_blocked_ip,
    parse_ip_literal,
    validate_destination_url,
)
from app.settings import SettingsError, load_settings
from app.worker import main as worker


@pytest.mark.parametrize(
    "ip_text",
    [
        "127.0.0.1",
        "127.255.255.254",
        "10.0.0.1",
        "172.16.0.1",
        "172.31.255.254",
        "192.168.1.1",
        "169.254.169.254",
        "169.254.0.1",
        "0.0.0.0",
        "0.0.0.1",
        "100.64.0.1",
        "192.0.2.1",
        "198.18.0.1",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "::1",
        "::",
        "fc00::1",
        "fd12:3456:789a::1",
        "fe80::1",
        "ff02::1",
        "2001:db8::1",
        "64:ff9b::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:192.168.1.1",
    ],
)
def test_blocked_ipv4_ipv6_and_mapped_ranges(ip_text):
    ip = ipaddress.ip_address(ip_text)
    assert is_blocked_ip(ip) is True


@pytest.mark.parametrize(
    "ip_text",
    [
        "8.8.8.8",
        "1.1.1.1",
        "93.184.216.34",
        "2606:4700:4700::1111",
        "::ffff:8.8.8.8",
    ],
)
def test_public_ips_are_allowed(ip_text):
    ip = ipaddress.ip_address(ip_text)
    assert is_blocked_ip(ip) is False


@pytest.mark.parametrize(
    ("host", "expected_ip"),
    [
        ("2130706433", "127.0.0.1"),
        ("0x7f000001", "127.0.0.1"),
        ("0177.0.0.1", "127.0.0.1"),
        ("0177.1", "127.0.0.1"),
        ("127.1", "127.0.0.1"),
        ("2852039166", "169.254.169.254"),
        ("0xa9fea9fe", "169.254.169.254"),
        ("0", "0.0.0.0"),
        ("[::ffff:169.254.169.254]", "::ffff:169.254.169.254"),
        ("fe80::1%eth0", "fe80::1"),
    ],
)
def test_nonstandard_ip_encodings_are_parsed_and_blocked(host, expected_ip):
    parsed = parse_ip_literal(host)
    assert parsed is not None
    assert parsed == ipaddress.ip_address(expected_ip)
    assert is_blocked_ip(parsed) is True


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/webhook",
        "gopher://127.0.0.1:6379/_INFO",
        "ws://example.com/socket",
        "http://example.com/webhook",
        "https://user:secret-pass@example.com/webhook",
        "https://127.0.0.1/webhook",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/webhook",
        "https://[::ffff:169.254.169.254]/latest/meta-data/",
        "https://2130706433/webhook",
        "https://0x7f000001/webhook",
        "https://0177.0.0.1/webhook",
        "https://metadata.google.internal/computeMetadata/v1/",
        "https://metadata.google.internal./computeMetadata/v1/",
        "https://metadata.goog/computeMetadata/v1/",
    ],
)
def test_disallowed_schemes_and_targets_are_rejected(url):
    with pytest.raises(SSRFBlockedError) as exc_info:
        validate_destination_url(url)
    message = str(exc_info.value)
    assert "secret-pass" not in message
    assert "169.254.169.254" not in message
    assert "127.0.0.1" not in message


def test_mixed_public_and_private_dns_records_are_rejected():
    def mixed_resolver(_host: str, port: int):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.12", port)),
        ]

    policy = NetworkPolicy(resolver=mixed_resolver)
    with pytest.raises(SSRFBlockedError) as exc_info:
        policy.validate_url("https://mixed.example/webhook", resolve_dns=True)
    assert "10.0.0.12" not in str(exc_info.value)


def test_allow_insecure_http_and_explicit_allowlist():
    def compose_resolver(host: str, port: int):
        assert host == "api"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.18.0.5", port))]

    # http:// still blocked without ALLOW_INSECURE_HTTP_DESTINATIONS
    strict_policy = NetworkPolicy(allow_insecure_http=False, allowed_hosts=("api:8000",), resolver=compose_resolver)
    with pytest.raises(SSRFBlockedError):
        strict_policy.validate_url("http://api:8000/webhooks/test", resolve_dns=True)

    # Allowed when both insecure HTTP and host:port allowlist are enabled
    dev_policy = NetworkPolicy(allow_insecure_http=True, allowed_hosts=("api:8000",), resolver=compose_resolver)
    validated = dev_policy.validate_url("http://api:8000/webhooks/test", resolve_dns=True)
    assert validated.host == "api"
    assert validated.port == 8000

    # Different port on same host is still blocked
    with pytest.raises(SSRFBlockedError):
        dev_policy.validate_url("http://api:9000/metrics", resolve_dns=True)


def test_dns_rebinding_is_prevented_by_single_lookup_and_ip_pinning(monkeypatch):
    # Simulate DNS rebinding: 1st lookup returns public IP, 2nd returns 127.0.0.1.
    lookup_calls = 0

    def rebinding_resolver(_host: str, port: int):
        nonlocal lookup_calls
        lookup_calls += 1
        if lookup_calls == 1:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    connected_targets = []

    class FakeSocket:
        def __init__(self, family, socktype):
            self.family = family
            self.socktype = socktype

        def settimeout(self, timeout):
            pass

        def connect(self, sockaddr):
            connected_targets.append(sockaddr)

        def setsockopt(self, *args):
            pass

        def close(self):
            pass

    monkeypatch.setattr(socket, "socket", FakeSocket)
    policy = NetworkPolicy(resolver=rebinding_resolver)
    backend = PinnedNetworkBackend(policy)

    # First connection resolves once -> gets 93.184.216.34 -> pins socket directly to 93.184.216.34
    stream = backend.connect_tcp("rebind.example", 443, timeout=5.0)
    assert stream is not None
    assert lookup_calls == 1
    assert connected_targets == [("93.184.216.34", 443)]

    # Second connection resolves -> gets 127.0.0.1 -> blocked before socket.connect is called
    with pytest.raises(SSRFBlockedError):
        backend.connect_tcp("rebind.example", 443, timeout=5.0)
    assert lookup_calls == 2
    assert connected_targets == [("93.184.216.34", 443)]


def test_transport_connects_to_pinned_ip_with_preserved_host_and_sni(monkeypatch):
    tls_calls = []

    class RecordingStream:
        def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            tls_calls.append(server_hostname)
            raise RuntimeError("stop-after-sni-check")

        def close(self):
            pass

    connected_targets = []

    def resolver(_host: str, port: int):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    class FakeSocket:
        def __init__(self, family, socktype):
            pass

        def settimeout(self, timeout):
            pass

        def connect(self, sockaddr):
            connected_targets.append(sockaddr)

        def setsockopt(self, *args):
            pass

        def close(self):
            pass

    monkeypatch.setattr(socket, "socket", FakeSocket)
    monkeypatch.setattr("app.delivery.network_policy.SyncStream", lambda _sock: RecordingStream())

    policy = NetworkPolicy(resolver=resolver)
    transport = SSRFProtectedTransport(policy=policy)
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        with pytest.raises(RuntimeError, match="stop-after-sni-check"):
            client.post("https://webhooks.example.com:8443/ingest", json={"ok": True})

    assert connected_targets == [("93.184.216.34", 8443)]
    assert tls_calls == ["webhooks.example.com"]


def test_end_to_end_pinned_http_delivery_to_allowlisted_nonstandard_port():
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append(SimpleNamespace(path=self.path, host=self.headers.get("Host"), body=body))
            self.send_response(204)
            self.end_headers()

        def log_message(self, format, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        lookups = 0

        def local_resolver(host: str, target_port: int):
            nonlocal lookups
            lookups += 1
            assert host == "api.local"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", target_port))]

        policy = NetworkPolicy(
            allow_insecure_http=True,
            allowed_hosts=(f"api.local:{port}",),
            resolver=local_resolver,
        )
        transport = SSRFProtectedTransport(policy=policy)
        with httpx.Client(transport=transport, follow_redirects=False) as client:
            response = client.post(f"http://api.local:{port}/webhooks/test", json={"hello": "world"})

        assert response.status_code == 204
        assert lookups == 1
        assert len(received) == 1
        assert received[0].path == "/webhooks/test"
        assert received[0].host == f"api.local:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_worker_records_ssrf_block_as_non_retryable_without_leaking_ip(database, monkeypatch, caplog):
    monkeypatch.setattr(worker, "DELIVERY_URL", "http://169.254.169.254/latest/meta-data/")
    monkeypatch.setattr(worker, "ALLOW_INSECURE_HTTP_DESTINATIONS", True)
    monkeypatch.setattr(worker, "DELIVERY_ALLOWED_HOSTS", ())
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 5)

    with database() as db:
        event = Event(event_type="test.ssrf", payload={"k": "v"})
        db.add(event)
        db.commit()
        db.refresh(event)
        event_id = event.id

    claimed = worker.claim_events()
    assert len(claimed) == 1

    with caplog.at_level(logging.INFO):
        worker.deliver_event(*claimed[0], client=None)

    with database() as db:
        event = db.get(Event, event_id)
        attempt = db.scalar(select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id))
        assert event.status == "failed"
        assert event.next_attempt_at is None
        assert attempt.status == "failed"
        assert attempt.response_status is None
        assert attempt.error is not None
        assert "169.254.169.254" not in attempt.error
        assert "169.254.169.254" not in (event.last_error or "")

    assert "169.254.169.254" not in caplog.text


def test_settings_rejects_invalid_delivery_allowed_hosts():
    with pytest.raises(SettingsError, match="DELIVERY_ALLOWED_HOSTS"):
        load_settings(env={"DATABASE_URL": "sqlite://", "DELIVERY_ALLOWED_HOSTS": "api:notaport"})
