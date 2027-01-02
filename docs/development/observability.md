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
- **Leading worker:** `relaygrid_worker_is_leader{role="maintenance"}`. `sum()` over all workers should be `1`.
- **Expired leases:** `relaygrid_expired_leases_count` (processing rows older than `PROCESSING_LEASE_SECONDS`).

Queue gauges are refreshed by the leading worker at most once every `QUEUE_METRICS_REFRESH_SECONDS` (default `15`). Scrapes read cached gauges and do not query PostgreSQL. If a refresh fails, the worker logs the error class and retains its last successful values.

### Which worker leads

With several workers, one of them cleans up old events and refreshes the queue gauges. All of them keep claiming and delivering events. The leader holds a row in `worker_leases` for `WORKER_MAINTENANCE_LEASE_SECONDS` (default `45`) and renews it after a third of that time.

- **Normal stop:** the leader ends its lease, and another worker takes over within about one `WORKER_POLL_INTERVAL`.
- **Crash:** another worker takes over once the lease has run out. Until then, no worker cleans up or refreshes the queue gauges.
- **Database clock:** the times come from PostgreSQL, so the clocks of the workers don't have to agree.
- **`fencing_token`:** grows by one with every new term and never starts again. The logs `worker_leadership_acquired`, `worker_leadership_lost` and `worker_leadership_released` contain it.

Workers that don't lead report `0` in the queue gauges. Use `max()`, or ask only the leader:

```promql
max by (status) (relaygrid_queue_events)
relaygrid_queue_events and on (job, instance) relaygrid_worker_is_leader{role="maintenance"} == 1
```

Don't use `avg()` or `min()` for them, and check alerts that look at a single worker. An alert for a missing leader should wait longer than the lease:

```promql
sum(relaygrid_worker_is_leader{role="maintenance"}) < 1   # for: 2m
```

With `WORKER_LEADER_ELECTION_ENABLED=false`, every worker does the maintenance as before, and each of them reports `1`.

The lease is a table row and not a session advisory lock, because an advisory lock needs a connection of its own all the time and doesn't work behind PgBouncer's transaction pooling. Run the migrations before starting the new workers. Without the table, a worker logs `worker_leadership_check_failed` and keeps delivering, but does no maintenance.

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
