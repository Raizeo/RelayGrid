"""DNS deadlines, the connect deadline, and the DNS cache of the network policy."""

import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app.db.models import DeliveryAttempt, Event
from app.delivery import network_policy
from app.delivery.errors import DeliveryErrorCode, classify_delivery_failure
from app.delivery.network_policy import (
    DNSTimeoutError,
    NetworkPolicy,
    PinnedNetworkBackend,
    SSRFBlockedError,
    SSRFProtectedTransport,
)
from app.settings import load_settings
from app.worker import main as worker

PUBLIC_IP = "93.184.216.34"


def answer(port, *ips):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]


class FakeResolver:
    """Answers from a dict of host to IPs, and counts the lookups."""

    def __init__(self, hosts=None):
        self.hosts = hosts or {}
        self.calls = []

    def __call__(self, host, port):
        self.calls.append(host)
        ips = self.hosts.get(host, [PUBLIC_IP])
        if isinstance(ips, Exception):
            raise ips
        return answer(port, *ips)


@pytest.fixture
def hanging():
    """A resolver that hangs until the end of the test."""
    release = threading.Event()
    started = []

    def resolver(host, port):
        started.append(host)
        release.wait(30)
        return answer(port, PUBLIC_IP)

    resolver.started = started
    resolver.release = release
    yield resolver
    release.set()


@pytest.fixture
def clock():
    class Clock:
        now = 1000.0

        def __call__(self):
            return self.now

    return Clock()


def ips(addresses):
    return [str(item.ip) for item in addresses]


# ---- DNS deadline ----


def test_hanging_lookup_ends_at_the_dns_timeout(hanging):
    policy = NetworkPolicy(resolver=hanging, dns_timeout=0.1)
    started = time.monotonic()
    with pytest.raises(DNSTimeoutError) as raised:
        policy.resolve_and_validate("slow.example", 443)
    assert 0.09 <= time.monotonic() - started < 2
    assert "slow.example" not in str(raised.value)


def test_lookup_does_not_get_more_than_the_connect_timeout(hanging):
    backend = PinnedNetworkBackend(NetworkPolicy(resolver=hanging, dns_timeout=20))
    started = time.monotonic()
    with pytest.raises(network_policy.ConnectError):
        backend.connect_tcp("slow.example", 443, timeout=0.1)
    assert time.monotonic() - started < 2


def test_hanging_lookups_never_use_more_threads_than_allowed(hanging):
    policy = NetworkPolicy(resolver=hanging, dns_timeout=0.05, dns_max_lookups=2)
    for _ in range(5):
        with pytest.raises(DNSTimeoutError):
            policy.resolve_and_validate("slow.example", 443)
    assert len(hanging.started) == 2

    # The slots are free again when the lookups return.
    hanging.release.set()
    for _ in range(5):
        assert ips(policy.resolve_and_validate("slow.example", 443, timeout=5)) == [PUBLIC_IP]


def test_resolver_errors_keep_their_type_and_free_the_slot():
    resolver = FakeResolver({"gone.example": socket.gaierror(socket.EAI_NONAME, "unknown")})
    policy = NetworkPolicy(resolver=resolver, dns_max_lookups=1)
    for _ in range(3):
        with pytest.raises(socket.gaierror) as raised:
            policy.resolve_and_validate("gone.example", 443)
        assert not isinstance(raised.value, DNSTimeoutError)


def test_dns_timeout_is_classified_as_dns_error(hanging):
    policy = NetworkPolicy(resolver=hanging, dns_timeout=0.05)
    with httpx.Client(transport=SSRFProtectedTransport(policy=policy)) as client:
        with pytest.raises(httpx.ConnectError) as raised:
            client.get("https://slow.example/hook")
    assert classify_delivery_failure(error=raised.value) is DeliveryErrorCode.DNS_ERROR


def test_hanging_lookup_does_not_delay_process_exit():
    code = (
        "import time\n"
        "from app.delivery.network_policy import DNSTimeoutError, NetworkPolicy\n"
        "policy = NetworkPolicy(resolver=lambda host, port: time.sleep(60), dns_timeout=0.05)\n"
        "try:\n"
        "    policy.resolve_and_validate('slow.example', 443)\n"
        "except DNSTimeoutError:\n"
        "    print('timed out')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30
    )
    assert result.stdout.strip() == "timed out", result.stderr


@pytest.mark.parametrize(
    ("resolver_result", "status", "error"),
    [
        ("hang", "retry_scheduled", "dns_error"),
        ("private", "failed", None),
    ],
)
def test_worker_retries_dns_timeouts_but_not_blocked_addresses(
    database, monkeypatch, hanging, resolver_result, status, error
):
    resolver = hanging if resolver_result == "hang" else FakeResolver({"hook.example": ["10.0.0.5"]})
    with database() as db, db.begin():
        db.add(Event(idempotency_key="dns", event_type="x", payload={}))
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://hook.example/hook")

    [(event_id, attempt_id)] = worker.claim_events()
    policy = NetworkPolicy(resolver=resolver, dns_timeout=0.05)
    with worker.build_delivery_client(policy=policy) as client:
        worker.deliver_event(event_id, attempt_id, client=client)

    with database() as db:
        assert db.get(Event, event_id).status == status
        attempt = db.scalar(select(DeliveryAttempt))
        if error is not None:
            assert attempt.error_code == error
        assert "hook.example" not in (attempt.error or "")


# ---- connect deadline ----


@pytest.fixture
def fake_network(monkeypatch):
    """Sockets that take time only on a fake clock. Addresses in ``up`` accept."""

    network = SimpleNamespace(now=50.0, up=set(), attempts=[])

    class FakeSocket:
        def __init__(self, family, socktype):
            self.timeout = None

        def settimeout(self, timeout):
            self.timeout = timeout

        def connect(self, sockaddr):
            network.attempts.append((sockaddr[0], self.timeout))
            if sockaddr[0] not in network.up:
                network.now += self.timeout
                raise TimeoutError("timed out")

        def setsockopt(self, *args):
            pass

        def close(self):
            pass

    class FakeTime:
        @staticmethod
        def monotonic():
            return network.now

    monkeypatch.setattr(socket, "socket", FakeSocket)
    monkeypatch.setattr(network_policy, "time", FakeTime)
    return network


FOUR_IPS = ["93.184.216.1", "93.184.216.2", "93.184.216.3", "93.184.216.4"]


def test_all_addresses_share_one_connect_timeout(fake_network):
    policy = NetworkPolicy(resolver=FakeResolver({"multi.example": FOUR_IPS}))
    with pytest.raises(network_policy.ConnectTimeout):
        PinnedNetworkBackend(policy).connect_tcp("multi.example", 443, timeout=2.0)
    assert fake_network.now - 50.0 == pytest.approx(2.0)
    assert [ip for ip, _ in fake_network.attempts] == FOUR_IPS


def test_dead_first_address_leaves_time_for_the_next(fake_network):
    fake_network.up = {FOUR_IPS[1]}
    policy = NetworkPolicy(resolver=FakeResolver({"multi.example": FOUR_IPS[:2]}))
    assert PinnedNetworkBackend(policy).connect_tcp("multi.example", 443, timeout=2.0)
    assert fake_network.attempts == [(FOUR_IPS[0], 1.0), (FOUR_IPS[1], 1.0)]


def test_time_of_the_lookup_counts_towards_the_connect_timeout(fake_network):
    def slow_resolver(_host, port):
        fake_network.now += 1.5
        return answer(port, PUBLIC_IP)

    with pytest.raises(network_policy.ConnectTimeout):
        PinnedNetworkBackend(NetworkPolicy(resolver=slow_resolver)).connect_tcp(
            "slow.example", 443, timeout=2.0
        )
    assert fake_network.attempts == [(PUBLIC_IP, 0.5)]


def test_no_connect_timeout_means_no_deadline(fake_network):
    fake_network.up = {PUBLIC_IP}
    backend = PinnedNetworkBackend(NetworkPolicy(resolver=FakeResolver()))
    assert backend.connect_tcp("ok.example", 443)
    assert fake_network.attempts == [(PUBLIC_IP, None)]


# ---- cache ----


def test_cache_is_off_by_default():
    resolver = FakeResolver()
    policy = NetworkPolicy(resolver=resolver)
    for _ in range(3):
        policy.resolve_and_validate("a.example", 443)
    assert len(resolver.calls) == 3


def test_cache_hit_until_the_ttl(clock):
    resolver = FakeResolver()
    policy = NetworkPolicy(resolver=resolver, dns_cache_ttl=15, clock=clock)
    first = policy.resolve_and_validate("a.example", 443)
    clock.now += 14.9
    assert policy.resolve_and_validate("A.example.", 443) == first
    assert len(resolver.calls) == 1
    clock.now += 0.1
    policy.resolve_and_validate("a.example", 443)
    assert len(resolver.calls) == 2


def test_ports_have_their_own_entries(clock):
    policy = NetworkPolicy(resolver=FakeResolver(), dns_cache_ttl=15, clock=clock)
    assert policy.resolve_and_validate("a.example", 443)[0].sockaddr == (PUBLIC_IP, 443)
    assert policy.resolve_and_validate("a.example", 8443)[0].sockaddr == (PUBLIC_IP, 8443)


def test_ttl_is_capped(clock):
    resolver = FakeResolver()
    policy = NetworkPolicy(resolver=resolver, dns_cache_ttl=3600, clock=clock)
    policy.resolve_and_validate("a.example", 443)
    clock.now += 60
    policy.resolve_and_validate("a.example", 443)
    assert len(resolver.calls) == 2


def test_least_recently_used_entry_is_evicted(clock):
    resolver = FakeResolver()
    policy = NetworkPolicy(
        resolver=resolver, dns_cache_ttl=15, dns_cache_max_entries=2, clock=clock
    )
    for host in ("a.example", "b.example", "a.example", "c.example", "a.example"):
        policy.resolve_and_validate(host, 443)
    assert resolver.calls == ["a.example", "b.example", "c.example"]
    policy.resolve_and_validate("b.example", 443)
    assert resolver.calls[-1] == "b.example"


def test_answer_with_a_blocked_address_is_rejected_and_not_cached(clock):
    resolver = FakeResolver({"mixed.example": [PUBLIC_IP, "10.0.0.5"]})
    policy = NetworkPolicy(resolver=resolver, dns_cache_ttl=15, clock=clock)
    for _ in range(2):
        with pytest.raises(SSRFBlockedError):
            policy.resolve_and_validate("mixed.example", 443)
    assert len(resolver.calls) == 2


def test_errors_are_not_cached(clock):
    resolver = FakeResolver({"a.example": socket.gaierror(socket.EAI_AGAIN, "try again")})
    policy = NetworkPolicy(resolver=resolver, dns_cache_ttl=15, clock=clock)
    with pytest.raises(socket.gaierror):
        policy.resolve_and_validate("a.example", 443)
    resolver.hosts.clear()
    assert ips(policy.resolve_and_validate("a.example", 443)) == [PUBLIC_IP]


def test_cached_address_is_checked_again(clock, monkeypatch):
    resolver = FakeResolver()
    policy = NetworkPolicy(resolver=resolver, dns_cache_ttl=15, clock=clock)
    policy.resolve_and_validate("a.example", 443)

    monkeypatch.setattr(network_policy, "is_blocked_ip", lambda ip: str(ip) == PUBLIC_IP)
    with pytest.raises(SSRFBlockedError):
        policy.resolve_and_validate("a.example", 443)


def test_rebinding_during_the_ttl_keeps_the_validated_address(clock):
    resolver = FakeResolver({"rebind.example": [PUBLIC_IP]})
    policy = NetworkPolicy(resolver=resolver, dns_cache_ttl=15, clock=clock)
    policy.resolve_and_validate("rebind.example", 443)
    resolver.hosts["rebind.example"] = ["127.0.0.1"]
    assert ips(policy.resolve_and_validate("rebind.example", 443)) == [PUBLIC_IP]
    clock.now += 15
    with pytest.raises(SSRFBlockedError):
        policy.resolve_and_validate("rebind.example", 443)


def test_cache_is_safe_with_many_threads():
    hosts = {f"h{i}.example": [f"93.184.216.{i + 1}"] for i in range(20)}
    policy = NetworkPolicy(
        resolver=FakeResolver(hosts), dns_cache_ttl=15, dns_cache_max_entries=5, dns_timeout=20
    )

    def lookup(i):
        host = f"h{i % 20}.example"
        return ips(policy.resolve_and_validate(host, 443)) == hosts[host]

    with ThreadPoolExecutor(16) as pool:
        assert all(pool.map(lookup, range(2000)))
    assert len(policy._cache._entries) == 5


# ---- metric and settings ----


def test_every_lookup_reports_one_result(hanging, clock):
    results = []
    options = {"on_lookup": results.append, "dns_cache_ttl": 15, "clock": clock}
    resolver = FakeResolver(
        {"gone.example": socket.gaierror(socket.EAI_NONAME, "x"), "private.example": ["10.0.0.5"]}
    )
    policy = NetworkPolicy(resolver=resolver, **options)
    policy.resolve_and_validate("a.example", 443)
    policy.resolve_and_validate("a.example", 443)
    for host in ("gone.example", "private.example"):
        with pytest.raises((socket.gaierror, SSRFBlockedError)):
            policy.resolve_and_validate(host, 443)
    with pytest.raises(DNSTimeoutError):
        NetworkPolicy(resolver=hanging, dns_timeout=0.05, **options).resolve_and_validate("s", 443)
    assert results == ["miss", "hit", "error", "blocked", "timeout"]
    assert set(results) == set(network_policy.DNS_LOOKUP_RESULTS)


def test_worker_policy_uses_the_settings_and_counts_lookups(monkeypatch):
    monkeypatch.setenv("METRICS_ENABLED", "true")
    monkeypatch.setattr(worker, "DELIVERY_DNS_CACHE_TTL", 15.0)
    monkeypatch.setattr(network_policy, "_default_resolver", FakeResolver())
    policy = worker.build_network_policy()

    def count(result):
        return worker.DELIVERY_DNS_LOOKUPS_TOTAL.labels(result=result)._value.get()

    before = count("miss"), count("hit")
    policy.resolve_and_validate("a.example", 443)
    policy.resolve_and_validate("a.example", 443)
    assert (count("miss"), count("hit")) == (before[0] + 1, before[1] + 1)


@pytest.mark.parametrize(("delivery_timeout", "expected"), [("10", 5.0), ("30", 5.0), ("2", 1.0)])
def test_default_dns_timeout_leaves_time_to_connect(delivery_timeout, expected):
    env = {"DATABASE_URL": "sqlite://", "DELIVERY_TIMEOUT_SECONDS": delivery_timeout}
    env["WORKER_SHUTDOWN_GRACE_SECONDS"] = "60"
    assert load_settings(env=env).worker.delivery_dns_timeout_seconds == expected
