# Local Observability Guide

RelayGrid exposes Prometheus metrics and opt-in OpenTelemetry distributed tracing without leaking event payloads, credentials, or high-cardinality identifiers.

## Prometheus Metrics

### Endpoints

| Process | Local URL | Compose URL | Toggle |
| --- | --- | --- | --- |
| API | `http://127.0.0.1:8001/metrics` | `http://api:8000/metrics` | `METRICS_ENABLED` (`true` default; `false` returns `404`) |
| Worker | `http://127.0.0.1:9000/metrics` | `http://worker:9000/metrics` | `METRICS_ENABLED`, `WORKER_METRICS_PORT=0` disables |

`/metrics` endpoints are unauthenticated and intended only for trusted/internal scrape networks.

A sample scrape config lives at [infrastructure/prometheus/prometheus.yml](../../infrastructure/prometheus/prometheus.yml).

### Key Metrics to Watch

- **Ingestion health:** `rate(relaygrid_events_ingested_total[5m])` grouped by `outcome` (`accepted`, `duplicate`, `conflict`, `rejected`, `error`).
- **API latency:** `histogram_quantile(0.95, sum(rate(relaygrid_http_request_duration_seconds_bucket[5m])) by (le, route))`.
- **Delivery outcomes:** `rate(relaygrid_delivery_attempts_total[5m])` grouped by `outcome` (`delivered`, `retry_scheduled`, `failed`, `interrupted`).
- **Delivery latency:** `histogram_quantile(0.95, sum(rate(relaygrid_delivery_duration_seconds_bucket[5m])) by (le, outcome))`.
- **Worker errors:** `rate(relaygrid_worker_delivery_errors_total[5m])` (should remain `0`).
- **Queue depth:** `relaygrid_queue_events` by `status` (`pending`, `retry_scheduled`, `processing`, `failed`).
- **Oldest due work:** `relaygrid_queue_oldest_due_age_seconds` by scheduled status. A value of `0` means that status has no due event.
- **Expired leases:** `relaygrid_expired_leases_count` (processing rows older than `PROCESSING_LEASE_SECONDS`).

Queue gauges are refreshed by each worker at most once every `QUEUE_METRICS_REFRESH_SECONDS` (default `15`). Scrapes read cached gauges and do not query PostgreSQL. Each worker replica reports its own view of the shared database; when scraping multiple replicas, use `max()` across replicas for these cluster-wide values rather than `sum()`. If a refresh fails, the worker logs the error class and retains its last successful values.

## Distributed Tracing (OpenTelemetry + Jaeger)

Tracing is disabled by default until `OTEL_EXPORTER_OTLP_ENDPOINT` is configured.

Start the Compose stack with Jaeger enabled:

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318 docker compose --profile tracing up --build -d
```

Send an event, then open Jaeger at `http://127.0.0.1:16686` and inspect the trace spanning:

1. `POST /v1/events` (`relaygrid-api`)
2. `relaygrid.accept`
3. `relaygrid.claim` (`relaygrid-worker`)
4. `relaygrid.deliver`
5. Outbound HTTP `POST`

Only allowlisted attributes from `app/telemetry.py::EXPORTED_ATTRIBUTES` leave the process.

## Delivery latency and queue lag

- **End-to-end p95:** `histogram_quantile(0.95, sum(rate(relaygrid_event_end_to_end_latency_seconds_bucket[5m])) by (le))`
- **Queue lag p95:** `histogram_quantile(0.95, sum(rate(relaygrid_delivery_queue_lag_seconds_bucket[5m])) by (le, claim_type))`

High queue lag points to a backed-up worker. Low lag with a high `relaygrid_delivery_duration_seconds` points to a slow destination.

## Log correlation

Worker `delivery_finished` lines carry `request_id` (the event's stored `X-Request-ID`). API and worker lines carry `trace_id` and `span_id` only while tracing is active.

Example (illustrative values):

```json
{"message": "event_accepted", "logger": "relaygrid.api", "event_id": "7d0c...", "request_id": "order-42", "trace_id": "0af7651916cd43dd8448eb211c80319c", "span_id": "b7ad6b7169203331"}
{"message": "delivery_finished", "logger": "relaygrid.worker", "event_id": "7d0c...", "request_id": "order-42", "trace_id": "0af7651916cd43dd8448eb211c80319c", "span_id": "00f067aa0ba902b7"}
```
