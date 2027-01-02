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
- **Database pool pressure:** `relaygrid_db_pool_connections{service,state}` reports `checked_out` and active `overflow` connections for the `api` and `worker` pools. Compare checked-out connections with `DB_POOL_SIZE`; sustained overflow means the base pool is saturated.
- **Pool wait and timeouts:** use `histogram_quantile(0.95, sum by (le, service) (rate(relaygrid_db_pool_checkout_wait_seconds_bucket[5m])))` for p95 acquisition time and `rate(relaygrid_db_pool_checkout_timeouts_total[5m])` for timed out acquisitions. Checkout wait includes creating a new DB connection when the pool has spare capacity.

Queue gauges are refreshed by each worker at most once every `QUEUE_METRICS_REFRESH_SECONDS` (default `15`). Scrapes read cached gauges and do not query PostgreSQL. Each worker replica reports its own view of the shared database; when scraping multiple replicas, use `max()` across replicas for these cluster-wide values rather than `sum()`. If a refresh fails, the worker logs the error class and retains its last successful values.

### Database Pool Saturation Runbook

Each API and worker process owns a separate SQLAlchemy pool. `DB_POOL_SIZE` is the number of persistent connections per process and `DB_MAX_OVERFLOW` is its temporary headroom; maximum connections per process are `DB_POOL_SIZE + DB_MAX_OVERFLOW`. Check every API and worker replica, then compare the combined configured maximum with PostgreSQL's connection budget, including administration and migration connections.

1. Check `relaygrid_db_pool_connections{state="checked_out"}` against `DB_POOL_SIZE`, and inspect `state="overflow"`. Repeated overflow at the configured maximum indicates pool saturation.
2. Compare p95 pool checkout wait with API latency and worker delivery latency. Rising wait with low database query latency can point to too few connections or long-lived sessions; rising query latency points toward database load or slow queries.
3. Check `rate(relaygrid_db_pool_checkout_timeouts_total[5m])`. Any sustained nonzero rate means requests or worker jobs are failing to acquire a connection before the pool timeout.
4. Inspect PostgreSQL active sessions, lock waits, and slow queries. Reduce `WORKER_CONCURRENCY` or request concurrency while investigating if application demand is exceeding the database budget.
5. Increase `DB_POOL_SIZE` or `DB_MAX_OVERFLOW` only after calculating the total across all replicas and confirming PostgreSQL has capacity. Increasing per-process limits without checking that total can exhaust the server's connection limit.

Pool metrics are emitted by SQLAlchemy pool events and a timed pool acquisition hook; labels are restricted to the configured `api`/`worker` service and the `checked_out`/`overflow` state. No DSN, username, or request data is recorded.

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
