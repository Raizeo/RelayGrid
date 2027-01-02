import hashlib
import hmac
import logging
import json
import os
import random
import signal
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from functools import partial
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import UUID

import httpx
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.trace import SpanKind, StatusCode
from prometheus_client import start_http_server
from sqlalchemy import and_, case, delete, exists, func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased

from app import telemetry
from app.delivery.errors import DeliveryErrorCode, classify_delivery_failure
from app.delivery.network_policy import NetworkPolicy, SSRFBlockedError, SSRFProtectedTransport
from app.db.database import SessionLocal
from app.db.models import DeliveryAttempt, Event, DestinationDelivery, DestinationAttempt, Destination
from app.metrics import (
    STALE_LEASE_REJECTIONS,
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
WORKER_HEALTH_HOST = _worker_settings.health_host
WORKER_HEALTH_PORT = _worker_settings.health_port
WORKER_HEALTH_MAX_STALL_SECONDS = _worker_settings.health_max_stall_seconds
WORKER_SHUTDOWN_GRACE_SECONDS = _worker_settings.shutdown_grace_seconds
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
            "health_host",
            "health_port",
            "completed",
            "pending",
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
_queue_metrics_refresh_lock = threading.Lock()
_queue_metrics_last_refresh: float | None = None
_worker_heartbeat_lock = threading.Lock()
_worker_heartbeat_at = time.monotonic()


def mark_worker_heartbeat() -> None:
    global _worker_heartbeat_at
    with _worker_heartbeat_lock:
        _worker_heartbeat_at = time.monotonic()


def _worker_is_fresh() -> bool:
    with _worker_heartbeat_lock:
        heartbeat_at = _worker_heartbeat_at
    return time.monotonic() - heartbeat_at <= WORKER_HEALTH_MAX_STALL_SECONDS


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


def work_max_attempts(work) -> int:
    return work.max_attempts_snapshot if isinstance(work, DestinationDelivery) else MAX_ATTEMPTS


def destination_signing_secret(version: str | None) -> str | None:
    if version is None:
        return None
    try:
        keys = json.loads(os.getenv("DELIVERY_SIGNING_SECRETS_JSON", "{}"))
    except (TypeError, ValueError):
        return None
    secret = keys.get(version) if isinstance(keys, dict) else None
    return secret if isinstance(secret, str) and secret else None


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


def claim_events(now: datetime | None = None, batch_size: int | None = None, *, work_model=Event, attempt_model=DeliveryAttempt) -> list[tuple[UUID, UUID]]:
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
        predecessor = aliased(work_model)
        scope = [predecessor.destination_id == work_model.destination_id] if work_model is DestinationDelivery else [predecessor.destination_ids.is_(None)]
        has_blocking_predecessor = exists(
            select(1).where(
                *scope,
                predecessor.ordering_key == work_model.ordering_key,
                predecessor.ordering_key.is_not(None),
                (predecessor.ordering_position < work_model.ordering_position) if work_model is DestinationDelivery else or_(predecessor.created_at < work_model.created_at, and_(predecessor.created_at == work_model.created_at, predecessor.id < work_model.id)),
                predecessor.status != "delivered",
                predecessor.ordering_released_at.is_(None),
            )
        )
        candidates = db.scalars(
            select(work_model)
            .where(
                or_(
                    (work_model.status.in_(("pending", "retry_scheduled")))
                    & or_(work_model.next_attempt_at.is_(None), work_model.next_attempt_at <= effective_now),
                    (work_model.status == "processing") & (work_model.processing_started_at <= lease_cutoff),
                ),
                ~has_blocking_predecessor,
                *([work_model.destination_ids.is_(None)] if work_model is Event else []),
            )
            .order_by(work_model.created_at, work_model.id)
            .limit(batch_size or BATCH_SIZE)
            .with_for_update(skip_locked=True)
        ).all()

        for event in candidates:
            is_reclaimed = event.status == "processing"
            if is_reclaimed:
                stale_attempts = db.scalars(
                    select(attempt_model)
                    .where(attempt_model.event_id == event.id, attempt_model.status == "processing")
                    .order_by(attempt_model.attempt_number.desc())
                ).all()
                for previous in stale_attempts:
                    started_at = aware_utc(previous.started_at)
                    previous.status = "interrupted"
                    previous.error = "Worker lease expired before attempt completed"
                    previous.error_code = DeliveryErrorCode.LEASE_EXPIRED
                    previous.completed_at = max(effective_now, started_at)
                    previous.duration_ms = max(
                        0, int((effective_now - started_at).total_seconds() * 1000)
                    )
                    interrupted_count += 1

            if event.attempts >= (event.max_attempts_snapshot if work_model is DestinationDelivery else MAX_ATTEMPTS):
                event.status = "failed"
                event.last_error = event.last_error or "Maximum delivery attempts exhausted after worker interruption"
                event.error_code = DeliveryErrorCode.MAX_ATTEMPTS_EXHAUSTED
                event.processing_started_at = None
                event.next_attempt_at = None
                exhausted_count += 1
                continue

            event.attempts += 1
            event.lease_generation += 1
            event.status = "processing"
            if is_reclaimed:
                event.error_code = DeliveryErrorCode.LEASE_EXPIRED
            event.processing_started_at = effective_now
            event.next_attempt_at = None
            attempt = attempt_model(event_id=event.id, attempt_number=event.attempts, lease_generation=event.lease_generation, started_at=effective_now)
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
            .where(
                Event.destination_ids.is_(None),
                Event.status.in_(("delivered", "failed")),
                terminal_at <= cutoff,
                or_(
                    Event.status == "delivered",
                    Event.ordering_key.is_(None),
                    Event.ordering_released_at.is_not(None),
                ),
            )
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


def reject_stale_lease(event_id, attempt_id, stage):
    if metrics_enabled():
        STALE_LEASE_REJECTIONS.labels(stage=stage).inc()
    logger.info("stale_lease_rejected", extra={"event_id": str(event_id), "attempt_id": str(attempt_id)})


def owns_attempt(work, attempt) -> bool:
    return (
        work is not None and attempt is not None
        and attempt.event_id == work.id
        and work.status == "processing" and attempt.status == "processing"
        and work.lease_generation == attempt.lease_generation
        and work.attempts == attempt.attempt_number
    )


def deliver_event(event_id: UUID, attempt_id: UUID, client: httpx.Client | None = None, *, work_model=Event, attempt_model=DeliveryAttempt) -> None:
    """Attempt one delivery, in the trace of the request that created the event."""
    with suppress_instrumentation(), SessionLocal() as db:
        event = db.get(work_model, event_id)
        attempt = db.get(attempt_model, attempt_id)
        if not owns_attempt(event, attempt):
            reject_stale_lease(event_id, attempt_id, "pre_send")
            return
        envelope = {"id": str(event.event_id if work_model is DestinationDelivery else event.id), "event_type": event.event_type, "payload": event.payload}
        context, attributes = telemetry.parent(event.traceparent), trace_attributes(event)

    with telemetry.span("relaygrid.deliver", SpanKind.CONSUMER, context=context, attributes=attributes) as span:
        outcome = send_and_record(envelope, event_id, attempt_id, client, work_model=work_model, attempt_model=attempt_model)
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
    envelope: dict[str, Any], event_id: UUID, attempt_id: UUID, client: httpx.Client | None, *, work_model=Event, attempt_model=DeliveryAttempt
) -> str | None:
    """Returns the status of the attempt, or None if another worker has taken over."""
    with SessionLocal() as db:
        work = db.get(work_model, event_id)
        attempt = db.get(attempt_model, attempt_id)
        if not owns_attempt(work, attempt):
            reject_stale_lease(event_id, attempt_id, "pre_send")
            return None
        target_url = work.target_url if work_model is DestinationDelivery else DELIVERY_URL
        destination_headers = dict(work.headers_snapshot or {}) if work_model is DestinationDelivery else {}
        signing_secret = destination_signing_secret(work.signing_key_version) if work_model is DestinationDelivery else DELIVERY_SIGNING_SECRET
        max_attempts = work_max_attempts(work)
        disabled = work_model is DestinationDelivery and not db.get(Destination, work.destination_id).enabled
        retry_base = work.retry_backoff_base_snapshot if work_model is DestinationDelivery else BACKOFF_BASE
        retry_max = work.retry_backoff_max_snapshot if work_model is DestinationDelivery else BACKOFF_MAX
    owns_client = client is None
    client = client or build_delivery_client()
    started = time.monotonic()
    response_status: int | None = None
    retry_after_header: str | None = None
    error: str | None = None
    error_code: DeliveryErrorCode | None = None
    retryable = True

    body = serialize_envelope(envelope)
    headers = {"Content-Type": "application/json", **destination_headers}
    if disabled:
        error = "Destination is disabled"
        error_code = DeliveryErrorCode.HTTP_4XX_CLIENT
        retryable = False
    elif work_model is DestinationDelivery and work.signing_key_version and signing_secret is None:
        error = "Signing key version is unavailable or revoked"
        error_code = DeliveryErrorCode.HTTP_4XX_CLIENT
        retryable = False
    elif signing_secret:
        headers[SIGNATURE_HEADER] = sign_body(body, signing_secret)

    try:
        if error is not None:
            raise SSRFBlockedError(error)
        with client.stream("POST", target_url, content=body, headers=headers) as response:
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
        if error is None:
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
        event = db.scalar(select(work_model).where(work_model.id == event_id).with_for_update())
        attempt = db.scalar(select(attempt_model).where(attempt_model.id == attempt_id).with_for_update())
        if not owns_attempt(event, attempt):
            reject_stale_lease(event_id, attempt_id, "record")
            return None
        completed_at = max(now, aware_utc(attempt.started_at))
        attempt.completed_at = completed_at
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
        elif retryable and event.attempts < max_attempts:
            outcome = "retry_scheduled"
            if work_model is DestinationDelivery:
                upper = min(retry_max, retry_base * (2 ** max(0, event.attempts - 1)))
                delay = random.uniform(upper * 0.5, upper)
            else:
                delay = retry_delay(event.attempts)
            retry_at = now + timedelta(seconds=delay)
            upstream_retry_at = parse_retry_after(retry_after_header, now)
            if upstream_retry_at is not None and upstream_retry_at > retry_at:
                retry_at = upstream_retry_at
            retry_at = max(retry_at, completed_at)
            attempt.status = "retry_scheduled"
            attempt.next_retry_at = retry_at
            event.status = "retry_scheduled"
            event.error_code = error_code
            event.next_attempt_at = retry_at
        else:
            outcome = "failed"
            attempt.status = "failed"
            event.status = "failed"
            event.next_attempt_at = None
            event.error_code = (
                DeliveryErrorCode.MAX_ATTEMPTS_EXHAUSTED
                if retryable and event.attempts >= max_attempts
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


def start_worker_metrics_server(port: int | None = None, addr: str | None = None):
    """Start the worker Prometheus HTTP server when enabled and port > 0."""
    target_port = WORKER_METRICS_PORT if port is None else port
    target_addr = WORKER_METRICS_HOST if addr is None else addr
    if not metrics_enabled() or target_port <= 0:
        return None
    server, _thread = start_http_server(target_port, addr=target_addr)
    logger.info("worker_metrics_started", extra={"metrics_host": target_addr, "metrics_port": target_port})
    return server



def start_worker_health_server(port: int | None = None, addr: str | None = None):
    """Start private liveness and database readiness probes independently of metrics."""
    target_port = WORKER_HEALTH_PORT if port is None else port
    target_addr = WORKER_HEALTH_HOST if addr is None else addr
    if target_port <= 0:
        return None

    class ProbeHandler(BaseHTTPRequestHandler):
        def _respond(self, status_code: int, body: dict[str, str]) -> None:
            encoded = json.dumps(body).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            if self.path == "/health":
                if stopping.is_set() or not _worker_is_fresh():
                    self._respond(503, {"status": "unhealthy"})
                else:
                    self._respond(200, {"status": "healthy"})
                return

            if self.path == "/ready":
                if stopping.is_set() or not _worker_is_fresh():
                    self._respond(503, {"status": "unready"})
                    return
                try:
                    with suppress_instrumentation(), SessionLocal() as db:
                        db.execute(text("SELECT 1"))
                except SQLAlchemyError:
                    self._respond(503, {"status": "database_unavailable"})
                    return
                self._respond(200, {"status": "ready"})
                return

            self._respond(404, {"detail": "Not Found"})

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = ThreadingHTTPServer((target_addr, target_port), ProbeHandler)
    server.daemon_threads = True
    thread = threading.Thread(
        target=server.serve_forever,
        name="relaygrid-worker-health",
        daemon=True,
    )
    thread.start()
    logger.info("worker_health_started", extra={"health_host": target_addr, "health_port": target_port})
    return server


def _deliver_if_running(event_id: UUID, attempt_id: UUID, client: httpx.Client, **kwargs) -> None:
    """Do not start queued deliveries after shutdown has been requested."""
    if stopping.is_set():
        return
    deliver_event(event_id, attempt_id, client, **kwargs)


def _record_delivery_future(future: Future[Any]) -> None:
    if future.cancelled():
        return
    try:
        future.result()
    except Exception:
        if metrics_enabled():
            WORKER_DELIVERY_ERRORS_TOTAL.inc()
        logger.exception("delivery_worker_error")


def _drain_futures(pool: ThreadPoolExecutor, futures: list[Future[Any]]) -> bool:
    """Wait for a batch, then bound shutdown draining and cancel queued tasks."""
    pending = set(futures)
    deadline: float | None = None
    completed = 0

    while pending:
        if stopping.is_set() and deadline is None:
            deadline = time.monotonic() + WORKER_SHUTDOWN_GRACE_SECONDS
            for future in pending:
                future.cancel()

        timeout = 0.1
        if deadline is not None:
            timeout = max(0.0, min(timeout, deadline - time.monotonic()))
        done, pending = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)

        for future in done:
            if future.cancelled():
                continue
            completed += 1
            _record_delivery_future(future)

        if deadline is not None and pending and time.monotonic() >= deadline:
            active = sum(not future.done() for future in pending)
            logger.warning(
                "worker_shutdown_drain_timeout",
                extra={"completed": completed, "pending": active},
            )
            pool.shutdown(wait=False, cancel_futures=True)
            return False

    return True



def run_worker() -> None:
    logger.info(
        "worker_started",
        extra={"delivery_url": DELIVERY_URL, "signing_enabled": DELIVERY_SIGNING_SECRET is not None, "max_attempts": MAX_ATTEMPTS, "concurrency": WORKER_CONCURRENCY},
    )
    mark_worker_heartbeat()
    metrics_server = None
    health_server = None

    pool = ThreadPoolExecutor(
        max_workers=WORKER_CONCURRENCY,
        thread_name_prefix="relaygrid-delivery",
    )
    wait_for_pool = True
    next_retention_cleanup = 0.0
    destination_turn = True
    try:
        metrics_server = start_worker_metrics_server()
        health_server = start_worker_health_server()
        with build_delivery_client() as client:
            telemetry.instrument_client(client)

            while not stopping.is_set():
                mark_worker_heartbeat()

                monotonic_now = time.monotonic()
                if EVENT_RETENTION_DAYS > 0 and monotonic_now >= next_retention_cleanup:
                    try:
                        cleaned = cleanup_terminal_events()
                        if cleaned:
                            logger.info(
                                "terminal_event_retention_cleanup",
                                extra={"deleted": cleaned},
                            )
                    except Exception as exc:
                        logger.warning(
                            "terminal_event_retention_cleanup_failed",
                            extra={"error": type(exc).__name__},
                        )
                    next_retention_cleanup = (
                        monotonic_now + EVENT_RETENTION_INTERVAL_SECONDS
                    )

                if metrics_enabled():
                    refresh_queue_metrics()

                model, attempts_model = (DestinationDelivery, DestinationAttempt) if destination_turn else (Event, DeliveryAttempt)
                destination_turn = not destination_turn
                delivery_options = dict(work_model=model, attempt_model=attempts_model) if model is DestinationDelivery else {}
                claimed = claim_events(batch_size=min(BATCH_SIZE, WORKER_CONCURRENCY), **delivery_options)
                delivery = partial(_deliver_if_running, **delivery_options)
                mark_worker_heartbeat()

                futures = [
                    pool.submit(
                        delivery,
                        event_id,
                        attempt_id,
                        client,
                    )
                    for event_id, attempt_id in claimed
                ]

                if futures and not _drain_futures(pool, futures):
                    wait_for_pool = False
                    break

                mark_worker_heartbeat()

                if not claimed:
                    stopping.wait(POLL_INTERVAL)

    finally:
        pool.shutdown(wait=wait_for_pool, cancel_futures=True)

        if health_server is not None:
            health_server.shutdown()
            health_server.server_close()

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
