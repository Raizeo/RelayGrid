"""Outbound URL validation, IP classification, and DNS-rebinding-safe HTTP transport."""

from __future__ import annotations

import ipaddress
import os
import socket
import ssl
import stat
import threading
import time
import typing
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpcore
import httpx
from httpcore._backends.base import SOCKET_OPTION, NetworkStream
from httpcore._backends.sync import SyncBackend, SyncStream
from httpcore._exceptions import ConnectError, ConnectTimeout, map_exceptions

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
Resolver = Callable[[str, int], list[tuple[typing.Any, ...]]]

DEFAULT_DNS_TIMEOUT_SECONDS = 5.0
DEFAULT_DNS_CACHE_MAX_ENTRIES = 256
DEFAULT_DNS_MAX_LOOKUPS = 8
MAX_DNS_CACHE_TTL_SECONDS = 60.0

# Every result passed to a policy's ``on_lookup`` callback.
DNS_LOOKUP_RESULTS = ("hit", "miss", "timeout", "error", "blocked")

BLOCKED_METADATA_HOSTS = frozenset({"metadata.google.internal", "metadata.goog"})

EXTRA_BLOCKED_IPV4_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("100.64.0.0/10"),
    ipaddress.IPv4Network("192.0.0.0/24"),
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("198.18.0.0/15"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
    ipaddress.IPv4Network("255.255.255.255/32"),
)

EXTRA_BLOCKED_IPV6_NETWORKS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
    ipaddress.IPv6Network("100::/64"),
    ipaddress.IPv6Network("2001:db8::/32"),
)


class NetworkPolicyError(ValueError):
    """Base error for outbound destination policy violations."""


class SSRFBlockedError(NetworkPolicyError):
    """Raised when an outbound destination violates SSRF or scheme policy."""


@dataclass(frozen=True)
class AllowlistEntry:
    """Parsed entry from DELIVERY_ALLOWED_HOSTS (host, host:port, IP, or CIDR)."""

    host: str | None = None
    port: int | None = None
    network: IPNetwork | None = None

    @classmethod
    def parse(cls, raw: str) -> AllowlistEntry:
        entry = raw.strip().lower()
        if not entry:
            raise NetworkPolicyError("Allowlist entry must not be empty")

        if "/" in entry:
            try:
                return cls(network=ipaddress.ip_network(entry, strict=False))
            except ValueError as exc:
                raise NetworkPolicyError("Invalid CIDR allowlist entry") from exc

        # Bracketed IPv6 with optional port: [::1] or [::1]:8000
        if entry.startswith("["):
            closing = entry.find("]")
            if closing == -1:
                raise NetworkPolicyError("Invalid IPv6 allowlist entry")
            host = entry[1:closing]
            rest = entry[closing + 1 :]
            port = _parse_port_suffix(rest)
            return cls(host=_normalize_hostname(host), port=port)

        # Unbracketed IPv6 literal without port (e.g. ::1)
        if entry.count(":") >= 2:
            try:
                ip = ipaddress.IPv6Address(entry)
                return cls(network=ipaddress.ip_network(f"{ip}/128", strict=False))
            except ValueError as exc:
                raise NetworkPolicyError("Invalid IPv6 allowlist entry") from exc

        # host:port or host
        if ":" in entry:
            host_part, port_part = entry.rsplit(":", 1)
            port = _parse_port_str(port_part)
            return cls(host=_normalize_hostname(host_part), port=port)

        return cls(host=_normalize_hostname(entry))

    def matches_host(self, host: str, port: int) -> bool:
        if self.host is None:
            return False
        if self.host != host:
            return False
        return self.port is None or self.port == port

    def matches_ip(self, ip: IPAddress) -> bool:
        if self.network is None:
            return False
        return ip.version == self.network.version and ip in self.network


@dataclass(frozen=True)
class ResolvedAddress:
    """A validated socket address produced by a single DNS lookup."""

    family: int
    ip: IPAddress
    sockaddr: tuple[typing.Any, ...]


@dataclass(frozen=True)
class ValidatedDestination:
    """Result of validating an outbound destination URL."""

    scheme: str
    host: str
    port: int
    resolved_ips: tuple[IPAddress, ...] = ()


def _parse_port_str(raw: str) -> int:
    if not raw.isdigit():
        raise NetworkPolicyError("Invalid port in allowlist entry")
    port = int(raw)
    if not (1 <= port <= 65535):
        raise NetworkPolicyError("Allowlist port must be between 1 and 65535")
    return port


def _parse_port_suffix(rest: str) -> int | None:
    if not rest:
        return None
    if not rest.startswith(":"):
        raise NetworkPolicyError("Invalid allowlist entry")
    return _parse_port_str(rest[1:])


def _normalize_hostname(host: str) -> str:
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    return cleaned.rstrip(".").lower()


def _parse_nonstandard_ipv4_part(part: str) -> int | None:
    if not part:
        return None
    lowered = part.lower()
    if lowered.startswith("0x"):
        digits = lowered[2:]
        if not digits or not all(ch in "0123456789abcdef" for ch in digits):
            return None
        return int(digits, 16)
    if lowered.startswith("0") and len(lowered) > 1:
        if not all(ch in "01234567" for ch in lowered):
            return None
        return int(lowered, 8)
    if not all(ch in "0123456789" for ch in lowered):
        return None
    return int(lowered, 10)


def _parse_nonstandard_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """Parse decimal, hex, octal, and shorthand IPv4 encodings (inet_aton rules)."""
    parts = host.split(".")
    if not (1 <= len(parts) <= 4):
        return None
    parsed: list[int] = []
    for part in parts:
        val = _parse_nonstandard_ipv4_part(part)
        if val is None or val < 0:
            return None
        parsed.append(val)

    if len(parsed) == 1:
        addr_int = parsed[0]
        if addr_int > 0xFFFFFFFF:
            return None
    elif len(parsed) == 2:
        a, b = parsed
        if a > 0xFF or b > 0xFFFFFF:
            return None
        addr_int = (a << 24) | b
    elif len(parsed) == 3:
        a, b, c = parsed
        if a > 0xFF or b > 0xFF or c > 0xFFFF:
            return None
        addr_int = (a << 24) | (b << 16) | c
    else:
        a, b, c, d = parsed
        if any(x > 0xFF for x in (a, b, c, d)):
            return None
        addr_int = (a << 24) | (b << 16) | (c << 8) | d

    return ipaddress.IPv4Address(addr_int)


def parse_ip_literal(host: str) -> IPAddress | None:
    """Parse standard IPv4/IPv6 literals as well as decimal/hex/octal IPv4 forms."""
    cleaned = _normalize_hostname(host)
    if not cleaned:
        return None
    # Strip IPv6 zone index (e.g. fe80::1%eth0) so it is still classified and blocked.
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        return _parse_nonstandard_ipv4(cleaned)


def is_blocked_ip(ip: IPAddress) -> bool:
    """Return True if the IP is loopback, private, link-local, metadata, or non-global."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_blocked_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None and is_blocked_ip(ip.sixtofour):
            return True
        if ip.teredo is not None and (is_blocked_ip(ip.teredo[0]) or is_blocked_ip(ip.teredo[1])):
            return True
        if (
            ip.is_loopback
            or ip.is_private
            or ip.is_link_local
            or ip.is_site_local
            or ip.is_multicast
            or ip.is_unspecified
            or ip.is_reserved
            or not ip.is_global
        ):
            return True
        return any(ip in network for network in EXTRA_BLOCKED_IPV6_NETWORKS)

    if (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or not ip.is_global
    ):
        return True
    return any(ip in network for network in EXTRA_BLOCKED_IPV4_NETWORKS)


def _default_resolver(host: str, port: int) -> list[tuple[typing.Any, ...]]:
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


class DNSTimeoutError(socket.gaierror):
    """Raised when a DNS lookup does not finish in time.

    As a ``gaierror`` it is retried and classified like any other DNS failure.
    """

    def __init__(self) -> None:
        super().__init__(socket.EAI_AGAIN, "DNS lookup timed out")


class _BoundedResolver:
    """Run lookups in daemon threads, with a deadline and a limit on their number.

    ``getaddrinfo`` cannot be cancelled. A hanging lookup keeps its slot until it
    returns, and while every slot is taken a new lookup only waits for its deadline.
    Daemon threads do not delay the exit of the process.
    """

    def __init__(self, resolver: Resolver, max_lookups: int) -> None:
        self._resolver = resolver
        self._slots = threading.BoundedSemaphore(max_lookups)

    def resolve(self, host: str, port: int, timeout: float) -> list[tuple[typing.Any, ...]]:
        deadline = time.monotonic() + timeout
        if not self._slots.acquire(timeout=max(0.0, timeout)):
            raise DNSTimeoutError()

        future: Future[list[tuple[typing.Any, ...]]] = Future()

        def lookup() -> None:
            try:
                result = self._resolver(host, port)
            except BaseException as exc:
                self._slots.release()
                future.set_exception(exc)
            else:
                self._slots.release()
                future.set_result(result)

        try:
            threading.Thread(target=lookup, name="relaygrid-dns", daemon=True).start()
        except BaseException:
            self._slots.release()
            raise

        try:
            return future.result(timeout=max(0.0, deadline - time.monotonic()))
        except FutureTimeoutError:
            if future.done():  # finished just now, or the resolver itself timed out
                return future.result()
            raise DNSTimeoutError() from None


class _DNSCache:
    """Small thread-safe LRU cache of resolver answers with a fixed lifetime."""

    def __init__(self, ttl: float, max_entries: int, clock: Callable[[], float]) -> None:
        self._ttl = ttl
        self._max_entries = max_entries
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[
            tuple[str, int], tuple[float, tuple[ResolvedAddress, ...]]
        ] = OrderedDict()

    def get(self, key: tuple[str, int]) -> tuple[ResolvedAddress, ...] | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, addresses = entry
            if self._clock() >= expires_at:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return addresses

    def put(self, key: tuple[str, int], addresses: tuple[ResolvedAddress, ...]) -> None:
        with self._lock:
            self._entries[key] = (self._clock() + self._ttl, addresses)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)


class NetworkPolicy:
    """Outbound destination policy enforcing schemes, IP ranges, and DNS pinning."""

    def __init__(
        self,
        *,
        allow_insecure_http: bool = False,
        allowed_hosts: tuple[str, ...] | list[str] = (),
        resolver: Resolver | None = None,
        dns_timeout: float = DEFAULT_DNS_TIMEOUT_SECONDS,
        dns_max_lookups: int = DEFAULT_DNS_MAX_LOOKUPS,
        dns_cache_ttl: float = 0.0,
        dns_cache_max_entries: int = DEFAULT_DNS_CACHE_MAX_ENTRIES,
        on_lookup: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``on_lookup`` gets one of ``DNS_LOOKUP_RESULTS`` per lookup, never the host."""
        self.allow_insecure_http = allow_insecure_http
        self._allowlist = tuple(AllowlistEntry.parse(item) for item in allowed_hosts if item.strip())
        self._dns_timeout = dns_timeout
        self._resolver = _BoundedResolver(resolver or _default_resolver, dns_max_lookups)
        self._cache = (
            _DNSCache(min(dns_cache_ttl, MAX_DNS_CACHE_TTL_SECONDS), dns_cache_max_entries, clock)
            if dns_cache_ttl > 0
            else None
        )
        self._on_lookup = on_lookup

    def is_host_allowed(self, host: str, port: int) -> bool:
        normalized = _normalize_hostname(host)
        return any(entry.matches_host(normalized, port) for entry in self._allowlist)

    def is_ip_allowed(self, ip: IPAddress) -> bool:
        target: IPAddress = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip
        return any(entry.matches_ip(target) for entry in self._allowlist)

    def validate_url(self, url: str, *, resolve_dns: bool = False) -> ValidatedDestination:
        """Validate URL syntax, scheme, host, and optionally DNS-resolved IPs."""
        if not isinstance(url, str) or not url.strip():
            raise SSRFBlockedError("Destination URL must not be empty")

        try:
            parsed = urlsplit(url.strip())
        except ValueError as exc:
            raise SSRFBlockedError("Destination URL is malformed") from exc

        scheme = parsed.scheme.lower()
        if scheme == "https":
            default_port = 443
        elif scheme == "http":
            if not self.allow_insecure_http:
                raise SSRFBlockedError("Insecure http:// destination is not allowed")
            default_port = 80
        else:
            raise SSRFBlockedError("Destination URL scheme is not allowed")

        if parsed.username is not None or parsed.password is not None:
            raise SSRFBlockedError("Destination URL must not contain credentials")

        if not parsed.hostname:
            raise SSRFBlockedError("Destination URL must include a valid host")

        if any(ch.isspace() or ord(ch) < 32 for ch in parsed.hostname):
            raise SSRFBlockedError("Destination URL host contains invalid characters")

        try:
            port = parsed.port if parsed.port is not None else default_port
        except ValueError as exc:
            raise SSRFBlockedError("Destination URL contains an invalid port") from exc

        if not (1 <= port <= 65535):
            raise SSRFBlockedError("Destination URL port is out of range")

        host = _normalize_hostname(parsed.hostname)
        if not host:
            raise SSRFBlockedError("Destination URL must include a valid host")

        host_allowed = self.is_host_allowed(host, port)
        literal_ip = parse_ip_literal(host)
        if literal_ip is not None:
            if not host_allowed and not self.is_ip_allowed(literal_ip) and is_blocked_ip(literal_ip):
                raise SSRFBlockedError("Destination IP address is blocked by network policy")
            return ValidatedDestination(scheme=scheme, host=host, port=port, resolved_ips=(literal_ip,))

        if not host_allowed and host in BLOCKED_METADATA_HOSTS:
            raise SSRFBlockedError("Destination host is blocked by network policy")

        if not resolve_dns:
            return ValidatedDestination(scheme=scheme, host=host, port=port)

        resolved = self.resolve_and_validate(host, port)
        return ValidatedDestination(
            scheme=scheme,
            host=host,
            port=port,
            resolved_ips=tuple(item.ip for item in resolved),
        )

    def _is_address_blocked(self, ip: IPAddress, *, host_allowed: bool) -> bool:
        return not host_allowed and not self.is_ip_allowed(ip) and is_blocked_ip(ip)

    def _record_lookup(self, result: str) -> None:
        if self._on_lookup is not None:
            self._on_lookup(result)

    def resolve_and_validate(
        self, host: str, port: int, *, timeout: float | None = None
    ) -> tuple[ResolvedAddress, ...]:
        """Resolve host once and reject if any returned IP is disallowed.

        The lookup takes at most ``timeout`` or the policy's DNS timeout, whichever is
        shorter. With the cache on, a recent answer is used if it still passes the policy.
        """
        normalized = _normalize_hostname(host)
        host_allowed = self.is_host_allowed(normalized, port)
        if not host_allowed and normalized in BLOCKED_METADATA_HOSTS:
            raise SSRFBlockedError("Destination host is blocked by network policy")

        key = (normalized, port)
        if self._cache is not None:
            cached = self._cache.get(key)
            if cached is not None and not any(
                self._is_address_blocked(item.ip, host_allowed=host_allowed) for item in cached
            ):
                self._record_lookup("hit")
                return cached

        limit = self._dns_timeout if timeout is None else min(timeout, self._dns_timeout)
        try:
            resolved = self._resolve_fresh(normalized, port, limit, host_allowed=host_allowed)
        except SSRFBlockedError:
            self._record_lookup("blocked")
            raise
        except DNSTimeoutError:
            self._record_lookup("timeout")
            raise
        except Exception:
            self._record_lookup("error")
            raise
        self._record_lookup("miss")
        if self._cache is not None:
            self._cache.put(key, resolved)
        return resolved

    def _resolve_fresh(
        self, host: str, port: int, timeout: float, *, host_allowed: bool
    ) -> tuple[ResolvedAddress, ...]:
        raw_results = self._resolver.resolve(host, port, timeout)
        if not raw_results:
            raise ConnectError("DNS resolution returned no addresses")

        resolved: list[ResolvedAddress] = []
        for entry in raw_results:
            family, _socktype, _proto, _canonname, sockaddr = entry
            if not sockaddr:
                continue
            raw_ip = str(sockaddr[0])
            ip_obj = parse_ip_literal(raw_ip)
            if ip_obj is None:
                raise SSRFBlockedError("Destination resolved to an invalid IP address")
            if self._is_address_blocked(ip_obj, host_allowed=host_allowed):
                raise SSRFBlockedError("Destination host resolved to a blocked network address")
            resolved.append(ResolvedAddress(family=family, ip=ip_obj, sockaddr=tuple(sockaddr)))

        if not resolved:
            raise ConnectError("DNS resolution returned no usable addresses")
        return tuple(resolved)


class PinnedNetworkBackend(SyncBackend):
    """httpcore SyncBackend that resolves once, validates all IPs, and pins the socket IP."""

    def __init__(self, policy: NetworkPolicy) -> None:
        self._policy = policy

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> NetworkStream:
        # One deadline for the lookup and every address together.
        deadline = None if timeout is None else time.monotonic() + timeout
        options = list(socket_options) if socket_options is not None else []
        normalized = _normalize_hostname(host)
        host_allowed = self._policy.is_host_allowed(normalized, port)

        literal_ip = parse_ip_literal(normalized)
        if literal_ip is not None:
            if not host_allowed and not self._policy.is_ip_allowed(literal_ip) and is_blocked_ip(literal_ip):
                raise SSRFBlockedError("Destination IP address is blocked by network policy")
            family = socket.AF_INET6 if literal_ip.version == 6 else socket.AF_INET
            sockaddr: tuple[typing.Any, ...] = (
                (str(literal_ip), port, 0, 0) if family == socket.AF_INET6 else (str(literal_ip), port)
            )
            candidates = (ResolvedAddress(family=family, ip=literal_ip, sockaddr=sockaddr),)
        else:
            exc_map = {socket.timeout: ConnectTimeout, OSError: ConnectError}
            with map_exceptions(exc_map):
                candidates = self._policy.resolve_and_validate(normalized, port, timeout=timeout)

        last_exc: Exception | None = None
        for index, candidate in enumerate(candidates):
            attempt_timeout: float | None = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    last_exc = last_exc or ConnectTimeout("timed out")
                    break
                # Share the rest of the time, so that one dead address cannot use all of it.
                attempt_timeout = remaining / (len(candidates) - index)
            sock: socket.socket | None = None
            try:
                sock = socket.socket(candidate.family, socket.SOCK_STREAM)
                if attempt_timeout is not None:
                    sock.settimeout(attempt_timeout)
                if local_address is not None:
                    sock.bind((local_address, 0))
                sock.connect(candidate.sockaddr)
                for option in options:
                    sock.setsockopt(*option)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return SyncStream(sock)
            except socket.timeout as exc:
                if sock is not None:
                    sock.close()
                last_exc = ConnectTimeout(str(exc))
            except OSError as exc:
                if sock is not None:
                    sock.close()
                last_exc = ConnectError(str(exc))

        assert last_exc is not None
        raise last_exc


def _validate_readable_file(path: str, *, setting_name: str) -> str:
    """Ensure a configured TLS file path exists, is a regular file, and is readable."""
    try:
        info = os.stat(path)
    except OSError:
        raise NetworkPolicyError(
            f"{setting_name} does not exist or is not accessible"
        ) from None
    if not stat.S_ISREG(info.st_mode):
        raise NetworkPolicyError(f"{setting_name} must be a regular file")
    try:
        with open(path, "rb"):
            pass
    except OSError:
        raise NetworkPolicyError(f"{setting_name} is not readable") from None
    return path


def build_delivery_ssl_context(
    *,
    ca_bundle_path: str | None = None,
    client_cert_path: str | None = None,
    client_key_path: str | None = None,
    client_key_password: str | None = None,
) -> ssl.SSLContext | None:
    """Build a fail-closed TLS 1.2+ SSLContext for custom CA bundles and/or mTLS.

    Returns ``None`` when no custom TLS options are configured so callers retain
    default system verification. Never disables certificate or hostname checks.
    """
    if not any(
        (ca_bundle_path, client_cert_path, client_key_path, client_key_password)
    ):
        return None

    if bool(client_cert_path) != bool(client_key_path):
        raise NetworkPolicyError(
            "DELIVERY_CLIENT_CERT_PATH and DELIVERY_CLIENT_KEY_PATH "
            "must both be set together"
        )
    if client_key_password is not None and not (client_cert_path and client_key_path):
        raise NetworkPolicyError(
            "DELIVERY_CLIENT_KEY_PASSWORD requires both "
            "DELIVERY_CLIENT_CERT_PATH and DELIVERY_CLIENT_KEY_PATH"
        )

    validated_ca = (
        _validate_readable_file(ca_bundle_path, setting_name="DELIVERY_CA_BUNDLE_PATH")
        if ca_bundle_path
        else None
    )
    validated_cert = (
        _validate_readable_file(
            client_cert_path, setting_name="DELIVERY_CLIENT_CERT_PATH"
        )
        if client_cert_path
        else None
    )
    validated_key = (
        _validate_readable_file(
            client_key_path, setting_name="DELIVERY_CLIENT_KEY_PATH"
        )
        if client_key_path
        else None
    )

    try:
        ctx = ssl.create_default_context(
            ssl.Purpose.SERVER_AUTH,
            cafile=validated_ca,
        )
    except (OSError, ssl.SSLError, ValueError):
        raise NetworkPolicyError(
            "Failed to load custom CA bundle from DELIVERY_CA_BUNDLE_PATH"
        ) from None

    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED

    if validated_cert and validated_key:
        # Use a non-interactive empty password callback when unset so OpenSSL
        # fails closed instead of blocking on stdin for an encrypted key.
        password: str | Callable[[], str] = (
            client_key_password if client_key_password is not None else (lambda: "")
        )
        try:
            ctx.load_cert_chain(
                certfile=validated_cert,
                keyfile=validated_key,
                password=password,
            )
        except (OSError, ssl.SSLError, ValueError):
            raise NetworkPolicyError(
                "Failed to load mTLS client certificate or key from "
                "DELIVERY_CLIENT_CERT_PATH and DELIVERY_CLIENT_KEY_PATH"
            ) from None

    return ctx


class SSRFProtectedTransport(httpx.HTTPTransport):
    """HTTPX transport enforcing outbound scheme policy, IP checks, and DNS pinning."""

    def __init__(
        self,
        *,
        policy: NetworkPolicy | None = None,
        verify: ssl.SSLContext | str | bool = True,
        cert: httpx._types.CertTypes | None = None,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits | None = None,
        local_address: str | None = None,
        retries: int = 0,
        socket_options: typing.Iterable[SOCKET_OPTION] | None = None,
    ) -> None:
        self._policy = policy or NetworkPolicy()
        effective_limits = limits or httpx.Limits(
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
        )
        ssl_context = httpx.create_ssl_context(
            verify=verify,
            cert=cert,
            trust_env=False,
        )
        # Disable trust_env and proxies so HTTP_PROXY/HTTPS_PROXY cannot bypass SSRF checks.
        super().__init__(
            verify=ssl_context,
            cert=None,
            trust_env=False,
            http1=http1,
            http2=http2,
            limits=effective_limits,
            proxy=None,
            local_address=local_address,
            retries=retries,
            socket_options=socket_options,
        )
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl_context,
            max_connections=effective_limits.max_connections,
            max_keepalive_connections=effective_limits.max_keepalive_connections,
            keepalive_expiry=effective_limits.keepalive_expiry,
            http1=http1,
            http2=http2,
            local_address=local_address,
            retries=retries,
            network_backend=PinnedNetworkBackend(self._policy),
            socket_options=socket_options,
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self._policy.validate_url(str(request.url), resolve_dns=False)
        return super().handle_request(request)


def validate_destination_url(
    url: str,
    *,
    policy: NetworkPolicy | None = None,
    resolve_dns: bool = False,
) -> ValidatedDestination:
    """Validate an outbound destination URL against the given or default network policy."""
    active_policy = policy or NetworkPolicy()
    return active_policy.validate_url(url, resolve_dns=resolve_dns)
