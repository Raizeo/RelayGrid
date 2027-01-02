import os

from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, Counter, Gauge, Histogram, generate_latest

from app.settings import parse_bool_str, parse_metrics_access


def metrics_enabled() -> bool:
    """Return whether Prometheus metrics collection and exposition are enabled."""
    return parse_bool_str(os.getenv("METRICS_ENABLED"), name="METRICS_ENABLED", default=True)


def metrics_access_mode() -> str:
    """Return the live /metrics exposure policy: public, api_key, or disabled."""
    return parse_metrics_access(os.getenv("METRICS_ACCESS"))


EVENTS_INGESTED_TOTAL = Counter(
    "relaygrid_events_ingested_total",
    "Total number of event ingestion requests by outcome.",
    labelnames=("outcome",),
)

INGESTION_OUTCOMES = ("accepted", "duplicate", "conflict", "rejected", "error")
for _outcome in INGESTION_OUTCOMES:
    EVENTS_INGESTED_TOTAL.labels(outcome=_outcome)

EVENTS_REPLAYED_TOTAL = Counter(
    "relaygrid_events_replayed_total",
    "Total number of event replay requests by outcome.",
    labelnames=("outcome",),
)

HTTP_REQUESTS_TOTAL = Counter(
    "relaygrid_http_requests_total",
    "Total number of HTTP requests handled by the API.",
    labelnames=("method", "route", "status_code"),
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "relaygrid_http_request_duration_seconds",
    "HTTP request latency in seconds.",
    labelnames=("method", "route"),
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

WORKER_EVENTS_CLAIMED_TOTAL = Counter(
    "relaygrid_worker_events_claimed_total",
    "Total number of events claimed by the worker for delivery.",
    labelnames=("claim_type",),
)

DELIVERY_ATTEMPTS_TOTAL = Counter(
    "relaygrid_delivery_attempts_total",
    "Total number of webhook delivery attempts by outcome.",
    labelnames=("outcome",),
)

DELIVERY_DURATION_SECONDS = Histogram(
    "relaygrid_delivery_duration_seconds",
    "Outbound webhook delivery attempt duration in seconds.",
    labelnames=("outcome",),
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
)

EVENTS_EXHAUSTED_TOTAL = Counter(
    "relaygrid_events_exhausted_total",
    "Total number of events marked failed after exhausting delivery attempts during lease recovery.",
)

WORKER_DELIVERY_ERRORS_TOTAL = Counter(
    "relaygrid_worker_delivery_errors_total",
    "Total number of unexpected errors while processing worker delivery tasks.",
)

QUEUE_EVENTS = Gauge(
    "relaygrid_queue_events",
    "Current number of events in each active or failed delivery queue state.",
    labelnames=("status",),
)

QUEUE_OLDEST_DUE_AGE_SECONDS = Gauge(
    "relaygrid_queue_oldest_due_age_seconds",
    "Age of the oldest due event in each scheduled queue state; zero when empty.",
    labelnames=("status",),
)

EXPIRED_LEASES_COUNT = Gauge(
    "relaygrid_expired_leases_count",
    "Current processing events whose worker lease has expired.",
)

EVENT_RETENTION_DELETED_TOTAL = Counter(
    "relaygrid_event_retention_deleted_total",
    "Total number of terminal events deleted by retention cleanup, by event status.",
    labelnames=("status",),
)

EVENT_RETENTION_CLEANUP_FAILURES_TOTAL = Counter(
    "relaygrid_event_retention_cleanup_failures_total",
    "Total number of failed retention cleanup runs in the worker.",
)

EVENT_RETENTION_DURATION_SECONDS = Histogram(
    "relaygrid_event_retention_duration_seconds",
    "Retention cleanup run duration in seconds.",
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
)

for _status in ("delivered", "failed"):
    EVENT_RETENTION_DELETED_TOTAL.labels(status=_status)

QUEUE_STATUSES = ("pending", "retry_scheduled", "processing", "failed")
for _status in QUEUE_STATUSES:
    QUEUE_EVENTS.labels(status=_status)
    QUEUE_OLDEST_DUE_AGE_SECONDS.labels(status=_status)


def render_metrics() -> tuple[bytes, str]:
    """Render the current Prometheus metrics payload and content type."""
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
