import hashlib
import hmac
import logging
import json
import random
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.trace import SpanKind, StatusCode
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import case, delete, func, or_, select, text

from app import telemetry
from app.delivery.errors import DeliveryErrorCode, classify_delivery_failure
from app.delivery.network_policy import NetworkPolicy, SSRFBlockedError, SSRFProtectedTransport
from app.db.database import SessionLocal
from app.db.models import DeliveryAttempt, Event
from app.metrics import (
    DELIVERY_ATTEMPTS_TOTAL,
    DELIVERY_DURATION_SECONDS,
    EVENTS_EXHAUSTED_TOTAL,
    EXPIRED_LEASES_COUNT,
    QUEUE_EVENTS,
    QUEUE_OLDEST_DUE_AGE_SECONDS,
    QUEUE_STATUSES,
    WORKER_EVENTS_CLAIMED_TOTAL,
    WORKER_DELIVERY_ERRORS_TOTAL,
    metrics_enabled,
)
from app.settings import get_settings

_settings = get_settings()
_worker_settings = _settings.worker

DELIVERY_URL = _worker_settings.delivery_url
DELIVERY_SIGNING_SECRET = _worker_settings.delivery_signing_secret
SIGNATURE_HEADER = "X-RelayGrid-Signature-V1"
ALLOW_INSECURE_HTTP_DESTINATIONS = _worker_settings.allow_insecure_http_destinations
DELIVERY_ALLOWED_HOSTS = _worker_settings.delivery_allowed_hosts
BATCH_SIZE = _worker_settings.batch_size
WORKER_CONCURRENCY = _worker_settings.concurrency
MAX_ATTEMPTS = _worker_settings.max_delivery_attempts
POLL_INTERVAL = _worker_settings.poll_interval_seconds
DELIVERY_TIMEOUT = _worker_settings.delivery_timeout_seconds
DELIVERY_MAX_RESPONSE_BYTES = _worker_settings.delivery_max_response_bytes
PROCESSING_LEASE = _worker_settings.processing_lease_seconds
BACKOFF_BASE = _worker_settings.retry_backoff_base_seconds
BACKOFF_MAX = _worker_settings.retry_backoff_max_seconds
WORKER_METRICS_HOST = _worker_settings.metrics_host
WORKER_METRICS_PORT = _worker_settings.metrics_port
WORKER_HEALTH_MAX_STALL_SECONDS = _worker_settings.health_max_stall_seconds
QUEUE_METRICS_REFRESH_SECONDS = _worker_settings.queue_metrics_refresh_seconds
RETRY_AFTER_MAX_SECONDS = _worker_settings.retry_after_max_seconds
EVENT_RETENTION_DAYS = _worker_settings.event_retention_days
EVENT_RETENTION_BATCH_SIZE = _worker_settings.event_retention_batch_size
EVENT_RETENTION_INTERVAL_SECONDS = _worker_settings.event_retention_interval_seconds

class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in (
            "event_id",
            "attempt_id",
            "response_status",
            "duration_ms",
            "error",
            "delivery_url",
            "signing_enabled",
            "max_attempts",
            "concurrency",
            "signal",
            "metrics_host",
            "metrics_port",
        ):
            if hasattr(record, key):
                data[key] = getattr(record, key)
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(data, default=str)


logging_handler = logging.StreamHandler()
logging_handler.setFormatter(JsonFormatter())
logging.basicConfig(level=_settings.log_level, handlers=[logging_handler])
logger = logging.getLogger("relaygrid.worker")
stopping = threading.Event()
_heartbeat_lock = threading.Lock()
_last_heartbeat: float | None = None
_queue_metrics_refresh_lock = threading.Lock()
_queue_metrics_last_refresh: float | None = None


def aware_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _db_now(db) -> datetime:
    """Return the PostgreSQL transaction clock (or aware UTC now on SQLite)."""
    if db.get_bind().dialect.name == "postgresql":
        return aware_utc(db.scalar(select(func.transaction_timestamp())))
    return datetime.now(timezone.utc)


def retry_delay(attempt_number: int, rng: random.Random | None = None) -> float:
    upper = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** max(0, attempt_number - 1)))
    return (rng or random).uniform(upper * 0.5, upper)


def refresh_queue_metrics(*, force: bool = False) -> bool:
    """Refresh cached queue gauges at most once per configured interval.

    Returns whether a database refresh was attempted. Errors preserve the last
    successful gauge values and are intentionally logged without DB exception text.
    """
    global _queue_metrics_last_refresh
    with _queue_metrics_refresh_lock:
        now_monotonic = time.monotonic()
        if (
            not force
            and _queue_metrics_last_refresh is not None
            and now_monotonic - _queue_metrics_last_refresh < QUEUE_METRICS_REFRESH_SECONDS
        ):
            return False
        # Rate limit failed refreshes too, so a broken DB cannot be hammered every poll.
        _queue_metrics_last_refresh = now_monotonic
        try:
            with SessionLocal() as db, db.begin():
                now = _db_now(db)
                counts = dict(
                    db.execute(
                        select(Event.status, func.count())
                        .where(Event.status.in_(QUEUE_STATUSES))
                        .group_by(Event.status)
                    ).all()
                )
                due_filter = Event.status.in_(("pending", "retry_scheduled")) & or_(
                    Event.next_attempt_at.is_(None), Event.next_attempt_at <= now
                )
                oldest_by_status = dict(
                    db.execute(
                        select(Event.status, func.min(Event.created_at))
                        .where(due_filter)
                        .group_by(Event.status)
                    ).all()
                )
                lease_cutoff = now - timedelta(seconds=PROCESSING_LEASE)
                expired_leases = db.scalar(
                    select(func.count()).where(
                        Event.status == "processing", Event.processing_started_at <= lease_cutoff
                    )
                ) or 0

            for status in QUEUE_STATUSES:
                QUEUE_EVENTS.labels(status=status).set(counts.get(status, 0))
                oldest = oldest_by_status.get(status)
                age_seconds = (
                    max(0.0, (now - aware_utc(oldest)).total_seconds()) if oldest is not None else 0.0
                )
                QUEUE_OLDEST_DUE_AGE_SECONDS.labels(status=status).set(age_seconds)
            EXPIRED_LEASES_COUNT.set(expired_leases)
        except Exception as exc:
            logger.warning(
                "queue_metrics_refresh_failed",
                extra={"error": type(exc).__name__},
            )
        return True


def parse_retry_after(header_value: str | None, now: datetime) -> datetime | None:
    """Parse an HTTP Retry-After header into a bounded UTC datetime, or None if invalid/past."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    reference = aware_utc(now)
    max_at = reference + timedelta(seconds=RETRY_AFTER_MAX_SECONDS)
    if raw.isascii() and raw.isdigit():
        delay = int(raw)
        if delay <= 0:
            return None
        return min(reference + timedelta(seconds=min(delay, RETRY_AFTER_MAX_SECONDS)), max_at)
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    target = aware_utc(parsed)
    if target <= reference:
        return None
    return min(target, max_at)


def claim_events(now: datetime | None = None, batch_size: int | None = None) -> list[tuple[UUID, UUID]]:
    """Claim due or lease-expired events and persist an in-flight attempt."""
    claimed: list[tuple[UUID, UUID]] = []
    traces: list[tuple[str | None, dict[str, str | int]]] = []
    interrupted_count = 0
    exhausted_count = 0
    fresh_claimed = 0
    reclaimed_claimed = 0
    started = time.time_ns()
    # The queries belong to no event yet, and most of the time they find none.
    with suppress_instrumentation(), SessionLocal() as db, db.begin():
        effective_now = aware_utc(now) if now is not None else _db_now(db)
        lease_cutoff = effective_now - timedelta(seconds=PROCESSING_LEASE)
        candidates = db.scalars(
            select(Event)
            .where(
                or_(
                    (Event.status.in_(("pending", "retry_scheduled")))
                    & or_(Event.next_attempt_at.is_(None), Event.next_attempt_at <= effective_now),
                    (Event.status == "processing") & (Event.processing_started_at <= lease_cutoff),
                )
            )
            .order_by(Event.created_at, Event.id)
            .limit(batch_size or BATCH_SIZE)
            .with_for_update(skip_locked=True)
        ).all()

        for event in candidates:
            is_reclaimed = event.status == "processing"
            if is_reclaimed:
                stale_attempts = db.scalars(
                    select(DeliveryAttempt)
                    .where(DeliveryAttempt.event_id == event.id, DeliveryAttempt.status == "processing")
                    .order_by(DeliveryAttempt.attempt_number.desc())
                ).all()
                for previous in stale_attempts:
                    previous.status = "interrupted"
                    previous.error = "Worker lease expired before attempt completed"
                    previous.error_code = DeliveryErrorCode.LEASE_EXPIRED
                    previous.completed_at = effective_now
                    previous.duration_ms = max(
                        0, int((effective_now - aware_utc(previous.started_at)).total_seconds() * 1000)
                    )
                    interrupted_count += 1

            if event.attempts >= MAX_ATTEMPTS:
                event.status = "failed"
                event.last_error = event.last_error or "Maximum delivery attempts exhausted after worker interruption"
                event.error_code = DeliveryErrorCode.MAX_ATTEMPTS_EXHAUSTED
                event.processing_started_at = None
                event.next_attempt_at = None
                exhausted_count += 1
                continue

            event.attempts += 1
            event.status = "processing"
            if is_reclaimed:
                event.error_code = DeliveryErrorCode.LEASE_EXPIRED
            event.processing_started_at = effective_now
            attempt = DeliveryAttempt(event_id=event.id, attempt_number=event.attempts, started_at=effective_now)
            db.add(attempt)
            db.flush()
            claimed.append((event.id, attempt.id))
            if is_reclaimed:
                reclaimed_claimed += 1
            else:
                fresh_claimed += 1
            traces.append((event.traceparent, trace_attributes(event)))

    if metrics_enabled():
        if interrupted_count:
            DELIVERY_ATTEMPTS_TOTAL.labels(outcome="interrupted").inc(interrupted_count)
        if exhausted_count:
            EVENTS_EXHAUSTED_TOTAL.inc(exhausted_count)
        if fresh_claimed:
            WORKER_EVENTS_CLAIMED_TOTAL.labels(claim_type="fresh").inc(fresh_claimed)
        if reclaimed_claimed:
            WORKER_EVENTS_CLAIMED_TOTAL.labels(claim_type="reclaimed").inc(reclaimed_claimed)

    for traceparent, attributes in traces:
        with telemetry.span(
            "relaygrid.claim", context=telemetry.parent(traceparent), start_time=started, attributes=attributes
        ):
            pass
    return claimed


def cleanup_terminal_events(now: datetime | None = None, batch_size: int | None = None) -> int:
    """Delete one bounded batch of terminal events past the configured retention age.

    Delivered events age from ``delivered_at``; failed events age from the most
    recent completed delivery attempt. Legacy terminal rows without those
    timestamps fall back to ``created_at``. Event row locks with SKIP LOCKED
    let multiple PostgreSQL workers clean independent batches concurrently.
    """
    if EVENT_RETENTION_DAYS <= 0:
        return 0
    limit = EVENT_RETENTION_BATCH_SIZE if batch_size is None else batch_size
    if limit < 1:
        raise ValueError("batch_size must be at least 1")

    deleted = 0
    with SessionLocal() as db, db.begin():
        effective_now = aware_utc(now) if now is not None else _db_now(db)
        cutoff = effective_now - timedelta(days=EVENT_RETENTION_DAYS)
        last_completed_at = (
            select(func.max(DeliveryAttempt.completed_at))
            .where(DeliveryAttempt.event_id == Event.id)
            .correlate(Event)
            .scalar_subquery()
        )
        terminal_at = case(
            (Event.status == "delivered", func.coalesce(Event.delivered_at, Event.created_at)),
            else_=func.coalesce(last_completed_at, Event.created_at),
        )
        candidates = db.scalars(
            select(Event)
            .where(Event.status.in_(("delivered", "failed")), terminal_at <= cutoff)
            .order_by(terminal_at, Event.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        ).all()
        event_ids = [event.id for event in candidates]
        if event_ids:
            # Explicitly remove attempts as well as relying on PostgreSQL's
            # ON DELETE CASCADE, keeping behavior consistent with SQLite tests.
            db.execute(delete(DeliveryAttempt).where(DeliveryAttempt.event_id.in_(event_ids)))
            result = db.execute(delete(Event).where(Event.id.in_(event_ids)))
            deleted = result.rowcount or 0
    return deleted


def trace_attributes(event: Event) -> dict[str, str | int]:
    return {"relaygrid.event.id": str(event.id), "relaygrid.attempt.number": event.attempts}


def deliver_event(event_id: UUID, attempt_id: UUID, client: httpx.Client | None = None) -> None:
    """Attempt one delivery, in the trace of the request that created the event."""
    with suppress_instrumentation(), SessionLocal() as db:
        event = db.get(Event, event_id)
        if event is None or event.status != "processing":
            return
        envelope = {"id": str(event.id), "event_type": event.event_type, "payload": event.payload}
        context, attributes = telemetry.parent(event.traceparent), trace_attributes(event)

    with telemetry.span("relaygrid.deliver", SpanKind.CONSUMER, context=context, attributes=attributes) as span:
        outcome = send_and_record(envelope, event_id, attempt_id, client)
        if outcome:
            span.set_attribute("relaygrid.delivery.outcome", outcome)
            if outcome != "delivered":
                span.set_status(StatusCode.ERROR)


def _drain_response(response: httpx.Response, max_bytes: int) -> None:
    """Drain at most max_bytes from a streaming response without buffering it."""
    if max_bytes <= 0:
        return
    drained = 0
    chunk_size = min(8192, max_bytes)
    try:
        for chunk in response.iter_raw(chunk_size=chunk_size):
            drained += len(chunk)
            if drained >= max_bytes:
                break
    except (httpx.RequestError, httpx.StreamError):
        # Status was already captured; exiting the stream context closes the response.
        return


def build_network_policy() -> NetworkPolicy:
    return NetworkPolicy(
        allow_insecure_http=ALLOW_INSECURE_HTTP_DESTINATIONS,
        allowed_hosts=DELIVERY_ALLOWED_HOSTS,
    )


def build_delivery_client(policy: NetworkPolicy | None = None) -> httpx.Client:
    transport = SSRFProtectedTransport(policy=policy or build_network_policy())
    return httpx.Client(timeout=DELIVERY_TIMEOUT, follow_redirects=False, transport=transport)


def serialize_envelope(envelope: dict[str, Any]) -> bytes:
    """Encode the request body. These exact bytes are both signed and sent."""
    return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sign_body(body: bytes, secret: str) -> str:
    """Return the V1 signature header value for a request body."""
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def send_and_record(
    envelope: dict[str, Any], event_id: UUID, attempt_id: UUID, client: httpx.Client | None
) -> str | None:
    """Returns the status of the attempt, or None if another worker has taken over."""
    owns_client = client is None
    client = client or build_delivery_client()
    started = time.monotonic()
    response_status: int | None = None
    retry_after_header: str | None = None
    error: str | None = None
    error_code: DeliveryErrorCode | None = None
    retryable = True

    body = serialize_envelope(envelope)
    headers = {"Content-Type": "application/json"}
    if DELIVERY_SIGNING_SECRET:
        headers[SIGNATURE_HEADER] = sign_body(body, DELIVERY_SIGNING_SECRET)

    try:
        with client.stream("POST", DELIVERY_URL, content=body, headers=headers) as response:
            response_status = response.status_code
            error_code = classify_delivery_failure(status_code=response_status)
            if 200 <= response.status_code < 300:
                retryable = False
            else:
                error = f"Destination returned HTTP {response.status_code}"
                retryable = response.status_code in (408, 425, 429) or response.status_code >= 500
                if retryable:
                    retry_after_header = response.headers.get("Retry-After")
            _drain_response(response, DELIVERY_MAX_RESPONSE_BYTES)
    except SSRFBlockedError as exc:
        error = str(exc)
        error_code = classify_delivery_failure(error=exc)
        retryable = False
    except httpx.InvalidURL as exc:
        error = "Invalid destination URL"
        error_code = classify_delivery_failure(error=exc)
        retryable = False
    except httpx.RequestError as exc:
        error = f"{type(exc).__name__}: {exc}"
        error_code = classify_delivery_failure(error=exc)
        retryable = True
    finally:
        if owns_client:
            client.close()

    elapsed_seconds = max(0.0, time.monotonic() - started)
    duration_ms = max(0, int(elapsed_seconds * 1000))
    outcome: str | None = None
    with SessionLocal() as db, db.begin():
        now = _db_now(db)
        event = db.scalar(select(Event).where(Event.id == event_id).with_for_update())
        attempt = db.get(DeliveryAttempt, attempt_id)
        if event is None or attempt is None or attempt.status != "processing":
            return None
        attempt.completed_at = now
        attempt.response_status = response_status
        attempt.error = error
        attempt.error_code = error_code
        attempt.duration_ms = duration_ms
        event.processing_started_at = None
        event.last_error = error

        if error is None:
            outcome = "delivered"
            attempt.status = "delivered"
            event.status = "delivered"
            event.error_code = None
            event.delivered_at = now
            event.next_attempt_at = None
        elif retryable and event.attempts < MAX_ATTEMPTS:
            outcome = "retry_scheduled"
            delay = retry_delay(event.attempts)
            retry_at = now + timedelta(seconds=delay)
            upstream_retry_at = parse_retry_after(retry_after_header, now)
            if upstream_retry_at is not None and upstream_retry_at > retry_at:
                retry_at = upstream_retry_at
            attempt.status = "retry_scheduled"
            attempt.next_retry_at = retry_at
            event.status = "retry_scheduled"
            event.error_code = error_code
            event.next_attempt_at = retry_at
        else:
            outcome = "failed"
            attempt.status = "failed"
            event.status = "failed"
            event.error_code = (
                DeliveryErrorCode.MAX_ATTEMPTS_EXHAUSTED
                if retryable and event.attempts >= MAX_ATTEMPTS
                else error_code
            )
            event.next_attempt_at = None
        outcome = attempt.status

    if outcome is not None and metrics_enabled():
        DELIVERY_ATTEMPTS_TOTAL.labels(outcome=outcome).inc()
        DELIVERY_DURATION_SECONDS.labels(outcome=outcome).observe(elapsed_seconds)

    logger.info(
        "delivery_finished",
        extra={"event_id": str(event_id), "attempt_id": str(attempt_id), "response_status": response_status, "duration_ms": duration_ms, "error": error},
    )
    return outcome


def record_heartbeat(timestamp: float | None = None) -> float:
    """Update the worker loop monotonic heartbeat timestamp."""
    global _last_heartbeat
    value = time.monotonic() if timestamp is None else timestamp
    with _heartbeat_lock:
        _last_heartbeat = value
    return value


def worker_health_status(
    *,
    now: float | None = None,
    max_stall_seconds: float | None = None,
) -> tuple[int, dict[str, Any]]:
    """Return HTTP status code and JSON body for worker liveness (`GET /health`)."""
    if stopping.is_set():
        return 503, {"status": "stopping"}
    with _heartbeat_lock:
        last = _last_heartbeat
    if last is None:
        return 503, {"status": "starting"}
    current = time.monotonic() if now is None else now
    threshold = WORKER_HEALTH_MAX_STALL_SECONDS if max_stall_seconds is None else max_stall_seconds
    age = max(0.0, current - last)
    if age > threshold:
        return 503, {"status": "stalled", "seconds_since_heartbeat": round(age, 2)}
    return 200, {"status": "ok", "seconds_since_heartbeat": round(age, 2)}


def worker_readiness_status() -> tuple[int, dict[str, Any]]:
    """Return HTTP status code and JSON body for worker readiness (`GET /ready`)."""
    if stopping.is_set():
        return 503, {"status": "stopping", "database": "skipped"}
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
    except Exception:
        return 503, {"status": "not_ready", "database": "error"}
    return 200, {"status": "ready", "database": "ok"}


class _WorkerProbeHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_bytes(self, status: int, content_type: str, payload: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        self._send_bytes(status, "application/json", json.dumps(body).encode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/health":
            status, body = worker_health_status()
            self._send_json(status, body)
        elif path == "/ready":
            status, body = worker_readiness_status()
            self._send_json(status, body)
        elif path == "/metrics":
            if not metrics_enabled():
                self._send_json(404, {"error": "metrics_disabled"})
                return
            self._send_bytes(200, CONTENT_TYPE_LATEST, generate_latest())
        else:
            self._send_json(404, {"error": "not_found"})


def start_worker_metrics_server(port: int | None = None, addr: str | None = None):
    """Start the worker HTTP server for `/health`, `/ready`, and (when enabled) `/metrics`.

    Setting `port <= 0` disables binding completely. When `METRICS_ENABLED=false`
    and `port > 0`, `/health` and `/ready` remain available while `/metrics` returns 404.
    """
    target_port = WORKER_METRICS_PORT if port is None else port
    target_addr = WORKER_METRICS_HOST if addr is None else addr
    if target_port <= 0:
        return None
    server = ThreadingHTTPServer((target_addr, target_port), _WorkerProbeHandler)
    thread = threading.Thread(target=server.serve_forever, name="relaygrid-worker-http", daemon=True)
    thread.start()
    logger.info("worker_metrics_started", extra={"metrics_host": target_addr, "metrics_port": target_port})
    return server


def run_worker() -> None:
    logger.info(
        "worker_started",
        extra={"delivery_url": DELIVERY_URL, "signing_enabled": DELIVERY_SIGNING_SECRET is not None, "max_attempts": MAX_ATTEMPTS, "concurrency": WORKER_CONCURRENCY},
    )
    record_heartbeat()
    metrics_server = start_worker_metrics_server()
    next_retention_cleanup = 0.0
    try:
        with build_delivery_client() as client:
            telemetry.instrument_client(client)
            with ThreadPoolExecutor(max_workers=WORKER_CONCURRENCY, thread_name_prefix="relaygrid-delivery") as pool:
                while not stopping.is_set():
                    record_heartbeat()
                    monotonic_now = time.monotonic()
                    if EVENT_RETENTION_DAYS > 0 and monotonic_now >= next_retention_cleanup:
                        try:
                            cleaned = cleanup_terminal_events()
                            if cleaned:
                                logger.info("terminal_event_retention_cleanup", extra={"deleted": cleaned})
                        except Exception as exc:
                            logger.warning(
                                "terminal_event_retention_cleanup_failed",
                                extra={"error": type(exc).__name__},
                            )
                        next_retention_cleanup = monotonic_now + EVENT_RETENTION_INTERVAL_SECONDS
                    if metrics_enabled():
                        refresh_queue_metrics()
                    claimed = claim_events(batch_size=min(BATCH_SIZE, WORKER_CONCURRENCY))
                    futures = [pool.submit(deliver_event, event_id, attempt_id, client) for event_id, attempt_id in claimed]
                    for future in as_completed(futures):
                        try:
                            future.result()
                        except Exception:
                            if metrics_enabled():
                                WORKER_DELIVERY_ERRORS_TOTAL.inc()
                            logger.exception("delivery_worker_error")
                    if not claimed:
                        stopping.wait(POLL_INTERVAL)
    finally:
        if metrics_server is not None:
            metrics_server.shutdown()
            metrics_server.server_close()
    logger.info("worker_stopped")


def _request_stop(signum: int, _frame: object) -> None:
    logger.info("worker_shutdown_requested", extra={"signal": signum})
    stopping.set()


if __name__ == "__main__":
    telemetry.start("relaygrid-worker")
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    run_worker()
    