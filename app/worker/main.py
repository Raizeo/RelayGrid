import logging
import json
import os
import random
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from uuid import UUID

import httpx
from sqlalchemy import or_, select

from app.db.database import SessionLocal
from app.db.models import DeliveryAttempt, Event


DELIVERY_URL = os.getenv("DELIVERY_URL", "http://127.0.0.1:8001/webhooks/test")
BATCH_SIZE = max(1, int(os.getenv("WORKER_BATCH_SIZE", "10")))
WORKER_CONCURRENCY = max(1, int(os.getenv("WORKER_CONCURRENCY", "4")))
MAX_ATTEMPTS = max(1, int(os.getenv("MAX_DELIVERY_ATTEMPTS", "5")))
POLL_INTERVAL = max(0.1, float(os.getenv("WORKER_POLL_INTERVAL", "2")))
DELIVERY_TIMEOUT = max(0.1, float(os.getenv("DELIVERY_TIMEOUT_SECONDS", "10")))
PROCESSING_LEASE = max(DELIVERY_TIMEOUT + 1, float(os.getenv("PROCESSING_LEASE_SECONDS", "60")))
BACKOFF_BASE = max(0.1, float(os.getenv("RETRY_BACKOFF_BASE_SECONDS", "2")))
BACKOFF_MAX = max(BACKOFF_BASE, float(os.getenv("RETRY_BACKOFF_MAX_SECONDS", "300")))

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
            "max_attempts",
            "concurrency",
            "signal",
        ):
            if hasattr(record, key):
                data[key] = getattr(record, key)
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(data, default=str)


logging_handler = logging.StreamHandler()
logging_handler.setFormatter(JsonFormatter())
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), handlers=[logging_handler])
logger = logging.getLogger("relaygrid.worker")
stopping = threading.Event()


def aware_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def retry_delay(attempt_number: int, rng: random.Random | None = None) -> float:
    upper = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** max(0, attempt_number - 1)))
    return (rng or random).uniform(upper * 0.5, upper)


def claim_events(now: datetime | None = None, batch_size: int | None = None) -> list[tuple[UUID, UUID]]:
    """Claim due or lease-expired events and persist an in-flight attempt."""
    now = now or datetime.now(timezone.utc)
    lease_cutoff = now - timedelta(seconds=PROCESSING_LEASE)
    claimed: list[tuple[UUID, UUID]] = []
    with SessionLocal() as db, db.begin():
        candidates = db.scalars(
            select(Event)
            .where(
                or_(
                    (Event.status.in_(("pending", "retry_scheduled")))
                    & or_(Event.next_attempt_at.is_(None), Event.next_attempt_at <= now),
                    (Event.status == "processing") & (Event.processing_started_at <= lease_cutoff),
                )
            )
            .order_by(Event.created_at, Event.id)
            .limit(batch_size or BATCH_SIZE)
            .with_for_update(skip_locked=True)
        ).all()

        for event in candidates:
            if event.status == "processing":
                previous = db.scalar(
                    select(DeliveryAttempt)
                    .where(DeliveryAttempt.event_id == event.id, DeliveryAttempt.status == "processing")
                    .order_by(DeliveryAttempt.attempt_number.desc())
                    .limit(1)
                )
                if previous:
                    previous.status = "interrupted"
                    previous.error = "Worker lease expired before attempt completed"
                    previous.completed_at = now
                    previous.duration_ms = max(0, int((now - aware_utc(previous.started_at)).total_seconds() * 1000))

            if event.attempts >= MAX_ATTEMPTS:
                event.status = "failed"
                event.last_error = event.last_error or "Maximum delivery attempts exhausted after worker interruption"
                event.processing_started_at = None
                continue

            event.attempts += 1
            event.status = "processing"
            event.processing_started_at = now
            attempt = DeliveryAttempt(event_id=event.id, attempt_number=event.attempts, started_at=now)
            db.add(attempt)
            db.flush()
            claimed.append((event.id, attempt.id))

    return claimed


def deliver_event(event_id: UUID, attempt_id: UUID, client: httpx.Client | None = None) -> None:
    owns_client = client is None
    client = client or httpx.Client(timeout=DELIVERY_TIMEOUT, follow_redirects=False)
    started = time.monotonic()
    response_status: int | None = None
    error: str | None = None
    retryable = True

    try:
        with SessionLocal() as db:
            event = db.get(Event, event_id)
            if event is None or event.status != "processing":
                return
            envelope = {"id": str(event.id), "event_type": event.event_type, "payload": event.payload}

        response = client.post(DELIVERY_URL, json=envelope)
        response_status = response.status_code
        if 200 <= response.status_code < 300:
            retryable = False
        else:
            error = f"Destination returned HTTP {response.status_code}"
            retryable = response.status_code in (408, 425, 429) or response.status_code >= 500
    except httpx.RequestError as exc:
        error = f"{type(exc).__name__}: {exc}"
        retryable = True
    finally:
        if owns_client:
            client.close()

    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    now = datetime.now(timezone.utc)
    with SessionLocal() as db, db.begin():
        event = db.scalar(select(Event).where(Event.id == event_id).with_for_update())
        attempt = db.get(DeliveryAttempt, attempt_id)
        if event is None or attempt is None or attempt.status != "processing":
            return
        attempt.completed_at = now
        attempt.response_status = response_status
        attempt.error = error
        attempt.duration_ms = duration_ms
        event.processing_started_at = None
        event.last_error = error

        if error is None:
            attempt.status = "delivered"
            event.status = "delivered"
            event.delivered_at = now
            event.next_attempt_at = None
        elif retryable and event.attempts < MAX_ATTEMPTS:
            delay = retry_delay(event.attempts)
            retry_at = now + timedelta(seconds=delay)
            attempt.status = "retry_scheduled"
            attempt.next_retry_at = retry_at
            event.status = "retry_scheduled"
            event.next_attempt_at = retry_at
        else:
            attempt.status = "failed"
            event.status = "failed"
            event.next_attempt_at = None

    logger.info(
        "delivery_finished",
        extra={"event_id": str(event_id), "attempt_id": str(attempt_id), "response_status": response_status, "duration_ms": duration_ms, "error": error},
    )


def run_worker() -> None:
    logger.info(
        "worker_started",
        extra={"delivery_url": DELIVERY_URL, "max_attempts": MAX_ATTEMPTS, "concurrency": WORKER_CONCURRENCY},
    )
    with httpx.Client(timeout=DELIVERY_TIMEOUT, follow_redirects=False) as client:
        with ThreadPoolExecutor(max_workers=WORKER_CONCURRENCY, thread_name_prefix="relaygrid-delivery") as pool:
            while not stopping.is_set():
                claimed = claim_events(batch_size=min(BATCH_SIZE, WORKER_CONCURRENCY))
                futures = [pool.submit(deliver_event, event_id, attempt_id, client) for event_id, attempt_id in claimed]
                for future in as_completed(futures):
                    try:
                        future.result()
                    except Exception:
                        logger.exception("delivery_worker_error")
                if not claimed:
                    stopping.wait(POLL_INTERVAL)
    logger.info("worker_stopped")


def _request_stop(signum: int, _frame: object) -> None:
    logger.info("worker_shutdown_requested", extra={"signal": signum})
    stopping.set()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    run_worker()
