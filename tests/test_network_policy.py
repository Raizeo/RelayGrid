import http.server
import ipaddress
import logging
import os
import shutil
import socket
import ssl
import subprocess
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app.db.models import DeliveryAttempt, Event
from app.delivery.errors import DeliveryErrorCode, classify_delivery_failure
from app.delivery.network_policy import (
    NetworkPolicy,
    NetworkPolicyError,
    PinnedNetworkBackend,
    SSRFBlockedError,
    SSRFProtectedTransport,
    build_delivery_ssl_context,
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


def _run_openssl(args: list[str], *, env: dict[str, str] | None = None) -> None:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl CLI is not available")
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    subprocess.run(
        [openssl, *args],
        check=True,
        capture_output=True,
        text=True,
        env=merged_env,
    )


def _create_ca(tmp_path, prefix: str):
    key = tmp_path / f"{prefix}.key"
    cert = tmp_path / f"{prefix}.crt"
    _run_openssl(
        [
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            f"/CN={prefix}",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
        ]
    )
    return cert, key


def _issue_cert(
    tmp_path,
    prefix: str,
    *,
    ca_cert,
    ca_key,
    cn: str,
    ext_lines: list[str],
    passphrase: str | None = None,
):
    key = tmp_path / f"{prefix}.key"
    csr = tmp_path / f"{prefix}.csr"
    cert = tmp_path / f"{prefix}.crt"
    ext = tmp_path / f"{prefix}.ext"
    ext.write_text("\n".join(ext_lines) + "\n", encoding="utf-8")

    _run_openssl(["genrsa", "-out", str(key), "2048"])
    if passphrase is not None:
        enc_key = tmp_path / f"{prefix}_enc.key"
        _run_openssl(
            [
                "pkcs8",
                "-topk8",
                "-v2",
                "aes-256-cbc",
                "-in",
                str(key),
                "-out",
                str(enc_key),
                "-passout",
                "env:RELAYGRID_TEST_KEY_PASS",
            ],
            env={"RELAYGRID_TEST_KEY_PASS": passphrase},
        )
        key = enc_key

    env = {"RELAYGRID_TEST_KEY_PASS": passphrase} if passphrase is not None else None
    csr_cmd = [
        "req",
        "-new",
        "-key",
        str(key),
        "-out",
        str(csr),
        "-subj",
        f"/CN={cn}",
    ]
    if passphrase is not None:
        csr_cmd += ["-passin", "env:RELAYGRID_TEST_KEY_PASS"]
    _run_openssl(csr_cmd, env=env)

    _run_openssl(
        [
            "x509",
            "-req",
            "-in",
            str(csr),
            "-CA",
            str(ca_cert),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(cert),
            "-days",
            "1",
            "-extfile",
            str(ext),
        ]
    )
    return cert, key


@pytest.fixture
def tls_material(tmp_path):
    if shutil.which("openssl") is None:
        pytest.skip("openssl CLI is not available")
    passphrase = "ephemeral-test-key-passphrase"
    ca_cert, ca_key = _create_ca(tmp_path, "relaygrid-test-ca")
    other_ca_cert, other_ca_key = _create_ca(tmp_path, "relaygrid-untrusted-ca")

    server_cert, server_key = _issue_cert(
        tmp_path,
        "server",
        ca_cert=ca_cert,
        ca_key=ca_key,
        cn="hooks.local",
        ext_lines=[
            "subjectAltName=DNS:hooks.local,IP:127.0.0.1",
            "extendedKeyUsage=serverAuth",
        ],
    )
    mismatch_cert, mismatch_key = _issue_cert(
        tmp_path,
        "server-mismatch",
        ca_cert=ca_cert,
        ca_key=ca_key,
        cn="wrong.example",
        ext_lines=[
            "subjectAltName=DNS:wrong.example",
            "extendedKeyUsage=serverAuth",
        ],
    )
    untrusted_server_cert, untrusted_server_key = _issue_cert(
        tmp_path,
        "server-untrusted",
        ca_cert=other_ca_cert,
        ca_key=other_ca_key,
        cn="hooks.local",
        ext_lines=[
            "subjectAltName=DNS:hooks.local,IP:127.0.0.1",
            "extendedKeyUsage=serverAuth",
        ],
    )
    client_cert, client_key = _issue_cert(
        tmp_path,
        "client",
        ca_cert=ca_cert,
        ca_key=ca_key,
        cn="relaygrid-worker",
        ext_lines=["extendedKeyUsage=clientAuth"],
    )
    enc_client_cert, enc_client_key = _issue_cert(
        tmp_path,
        "client-enc",
        ca_cert=ca_cert,
        ca_key=ca_key,
        cn="relaygrid-worker-enc",
        ext_lines=["extendedKeyUsage=clientAuth"],
        passphrase=passphrase,
    )
    other_client_cert, other_client_key = _issue_cert(
        tmp_path,
        "client-other",
        ca_cert=other_ca_cert,
        ca_key=other_ca_key,
        cn="other-worker",
        ext_lines=["extendedKeyUsage=clientAuth"],
    )
    return SimpleNamespace(
        tmp_path=tmp_path,
        passphrase=passphrase,
        ca_cert=ca_cert,
        other_ca_cert=other_ca_cert,
        server_cert=server_cert,
        server_key=server_key,
        mismatch_cert=mismatch_cert,
        mismatch_key=mismatch_key,
        untrusted_server_cert=untrusted_server_cert,
        untrusted_server_key=untrusted_server_key,
        client_cert=client_cert,
        client_key=client_key,
        enc_client_cert=enc_client_cert,
        enc_client_key=enc_client_key,
        other_client_cert=other_client_cert,
        other_client_key=other_client_key,
    )


@contextmanager
def _local_https_server(
    cert_file,
    key_file,
    *,
    ca_file=None,
    require_client_cert: bool = False,
):
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append(
                SimpleNamespace(
                    path=self.path,
                    host=self.headers.get("Host"),
                    body=body,
                )
            )
            self.send_response(204)
            self.end_headers()

        def log_message(self, format, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    server_ctx.load_cert_chain(certfile=str(cert_file), keyfile=str(key_file))
    if require_client_cert:
        assert ca_file is not None
        server_ctx.load_verify_locations(cafile=str(ca_file))
        server_ctx.verify_mode = ssl.CERT_REQUIRED
    server.socket = server_ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port, received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _pinned_local_policy(port: int) -> NetworkPolicy:
    def local_resolver(host: str, target_port: int):
        assert host == "hooks.local"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", target_port))]

    return NetworkPolicy(
        allow_insecure_http=False,
        allowed_hosts=(f"hooks.local:{port}",),
        resolver=local_resolver,
    )


def test_build_delivery_ssl_context_defaults_and_enforced_flags(tls_material):
    assert build_delivery_ssl_context() is None
    ctx = build_delivery_ssl_context(ca_bundle_path=str(tls_material.ca_cert))
    assert ctx is not None
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert ctx.check_hostname is True
    assert ctx.verify_mode == ssl.CERT_REQUIRED


def test_build_delivery_ssl_context_rejects_invalid_tls_inputs(tls_material):
    missing = str(tls_material.tmp_path / "does-not-exist.pem")
    malformed = tls_material.tmp_path / "malformed.pem"
    malformed.write_text("NOT-A-VALID-PEM-SECRET-MARKER", encoding="utf-8")

    bad_cases = [
        {"ca_bundle_path": missing},
        {"ca_bundle_path": str(tls_material.tmp_path)},
        {"ca_bundle_path": str(malformed)},
        {
            "client_cert_path": missing,
            "client_key_path": str(tls_material.client_key),
        },
        {
            "client_cert_path": str(tls_material.client_cert),
            "client_key_path": missing,
        },
        {
            "client_cert_path": str(tls_material.client_cert),
            "client_key_path": str(tls_material.other_client_key),
        },
        {
            "client_cert_path": str(tls_material.enc_client_cert),
            "client_key_path": str(tls_material.enc_client_key),
        },
        {
            "client_cert_path": str(tls_material.enc_client_cert),
            "client_key_path": str(tls_material.enc_client_key),
            "client_key_password": "wrong-secret-password",
        },
    ]
    for kwargs in bad_cases:
        with pytest.raises(NetworkPolicyError) as exc_info:
            build_delivery_ssl_context(**kwargs)
        message = str(exc_info.value)
        assert "wrong-secret-password" not in message
        assert "NOT-A-VALID-PEM-SECRET-MARKER" not in message
        assert tls_material.passphrase not in message


def test_build_delivery_ssl_context_rejects_unreadable_file(tls_material):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses POSIX file permission checks")
    unreadable = tls_material.tmp_path / "unreadable-ca.pem"
    unreadable.write_bytes(tls_material.ca_cert.read_bytes())
    os.chmod(unreadable, 0o000)
    try:
        with pytest.raises(NetworkPolicyError, match="not readable"):
            build_delivery_ssl_context(ca_bundle_path=str(unreadable))
    finally:
        os.chmod(unreadable, 0o600)


def test_custom_ca_accepts_trusted_server_and_rejects_untrusted_ca(tls_material):
    ctx = build_delivery_ssl_context(ca_bundle_path=str(tls_material.ca_cert))
    with _local_https_server(
        tls_material.server_cert, tls_material.server_key
    ) as (port, received):
        transport = SSRFProtectedTransport(
            policy=_pinned_local_policy(port),
            verify=ctx,
        )
        with httpx.Client(transport=transport, follow_redirects=False) as client:
            response = client.post(
                f"https://hooks.local:{port}/webhooks/test",
                json={"ok": True},
            )
        assert response.status_code == 204
        assert len(received) == 1
        assert received[0].host == f"hooks.local:{port}"

    with _local_https_server(
        tls_material.untrusted_server_cert, tls_material.untrusted_server_key
    ) as (port, _received):
        transport = SSRFProtectedTransport(
            policy=_pinned_local_policy(port),
            verify=ctx,
        )
        with httpx.Client(transport=transport, follow_redirects=False) as client:
            with pytest.raises(httpx.RequestError) as exc_info:
                client.post(
                    f"https://hooks.local:{port}/webhooks/test",
                    json={"ok": True},
                )
        assert (
            classify_delivery_failure(error=exc_info.value)
            == DeliveryErrorCode.TLS_ERROR
        )


def test_custom_ca_rejects_hostname_mismatch_with_tls_error(tls_material):
    ctx = build_delivery_ssl_context(ca_bundle_path=str(tls_material.ca_cert))
    with _local_https_server(
        tls_material.mismatch_cert, tls_material.mismatch_key
    ) as (port, _received):
        transport = SSRFProtectedTransport(
            policy=_pinned_local_policy(port),
            verify=ctx,
        )
        with httpx.Client(transport=transport, follow_redirects=False) as client:
            with pytest.raises(httpx.RequestError) as exc_info:
                client.post(
                    f"https://hooks.local:{port}/webhooks/test",
                    json={"ok": True},
                )
        assert (
            classify_delivery_failure(error=exc_info.value)
            == DeliveryErrorCode.TLS_ERROR
        )


@pytest.mark.parametrize("encrypted", [False, True])
def test_mtls_delivery_succeeds_with_client_cert_and_key(tls_material, encrypted):
    if encrypted:
        cert_path = str(tls_material.enc_client_cert)
        key_path = str(tls_material.enc_client_key)
        password = tls_material.passphrase
    else:
        cert_path = str(tls_material.client_cert)
        key_path = str(tls_material.client_key)
        password = None

    ctx = build_delivery_ssl_context(
        ca_bundle_path=str(tls_material.ca_cert),
        client_cert_path=cert_path,
        client_key_path=key_path,
        client_key_password=password,
    )
    with _local_https_server(
        tls_material.server_cert,
        tls_material.server_key,
        ca_file=tls_material.ca_cert,
        require_client_cert=True,
    ) as (port, received):
        transport = SSRFProtectedTransport(
            policy=_pinned_local_policy(port),
            verify=ctx,
        )
        with httpx.Client(transport=transport, follow_redirects=False) as client:
            response = client.post(
                f"https://hooks.local:{port}/webhooks/test",
                json={"mtls": True},
            )
        assert response.status_code == 204
        assert len(received) == 1


def test_mtls_missing_client_cert_rejected_with_tls_error(tls_material):
    ctx = build_delivery_ssl_context(ca_bundle_path=str(tls_material.ca_cert))
    with _local_https_server(
        tls_material.server_cert,
        tls_material.server_key,
        ca_file=tls_material.ca_cert,
        require_client_cert=True,
    ) as (port, _received):
        transport = SSRFProtectedTransport(
            policy=_pinned_local_policy(port),
            verify=ctx,
        )
        with httpx.Client(transport=transport, follow_redirects=False) as client:
            with pytest.raises(httpx.RequestError) as exc_info:
                client.post(
                    f"https://hooks.local:{port}/webhooks/test",
                    json={"mtls": False},
                )
        assert (
            classify_delivery_failure(error=exc_info.value)
            == DeliveryErrorCode.TLS_ERROR
        )


def test_ssrf_and_dns_pinning_still_blocked_with_custom_ssl_context(
    tls_material, monkeypatch
):
    connected = []

    class FakeSocket:
        def __init__(self, family, socktype):
            connected.append((family, socktype))

    monkeypatch.setattr(socket, "socket", FakeSocket)
    ctx = build_delivery_ssl_context(ca_bundle_path=str(tls_material.ca_cert))

    def private_resolver(_host: str, port: int):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.12", port))]

    policy = NetworkPolicy(allow_insecure_http=False, resolver=private_resolver)
    transport = SSRFProtectedTransport(policy=policy, verify=ctx)
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        with pytest.raises(SSRFBlockedError):
            client.post("https://169.254.169.254/latest/meta-data/", json={})
        with pytest.raises(SSRFBlockedError):
            client.post("https://internal.example/webhook", json={})

    assert connected == []
