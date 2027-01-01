# RelayGrid

**Reliable webhook delivery infrastructure for modern applications.**

RelayGrid is an open-source webhook delivery service for accepting, persisting, asynchronously delivering, and inspecting webhook events. The backend is a working API and worker; the Next.js dashboard is partly integrated and partly a prototype.

## Live Demo

**[Open RelayGrid Dashboard](https://relaygrid-frontend.vercel.app/)**

The dashboard is publicly accessible. Its Events view uses the API; several other views still use sample data and simulated interactions.

![RelayGrid Dashboard](frontend/public/relaygrid-dashboard.png)




## Why RelayGrid?

Webhook delivery is not always reliable. Receiving endpoints can become unavailable, networks can fail, and requests can time out.

RelayGrid currently addresses these challenges through:

- Durable event persistence.
- Asynchronous webhook delivery.
- Delivery status tracking.
- Retry scheduling.
- Concurrent event processing with PostgreSQL row locks and worker leases.
- Event listing, delivery attempt history, inspection, and replay.
- Idempotent event ingestion and structured API/worker logs.

## Architecture

```text
        Application
             |
             v
       FastAPI Ingestion
             |
             v
          PostgreSQL
        (Persistent Events)
             |
             v
      Background Worker
             |
             v
      HTTP Webhook Target
             |
       +-----+-----+
       |           |
    Success      Failure
       |           |
    Delivered    Retry
```

## Tech Stack

| Component | Technology |
|---|---|
| Backend API | FastAPI |
| Language | Python |
| Database | PostgreSQL |
| ORM | SQLAlchemy |
| HTTP Client | HTTPX |
| Containerization | Docker |
| Frontend | Next.js, React, TypeScript |
| Styling | Tailwind CSS, Custom CSS |
| Charts | Recharts |
| Deployment | Vercel |

## Current Features

- REST event ingestion, validation, optional single-key API authentication, and idempotency.
- PostgreSQL event persistence with JSONB payloads.
- Background delivery to one configured webhook URL, with persisted attempt history.
- Retry scheduling, dead-letter status, processing leases, and concurrent worker claims.
- Event listing, detail/attempt inspection, and replay endpoints.
- Health and readiness endpoints, request IDs, structured logs, and generated OpenAPI docs.

Tenant isolation, persisted destination management, and delivery metrics are planned or under development; see [ROADMAP.md](ROADMAP.md). Optional OpenTelemetry tracing is implemented (see [Tracing](#tracing)). Delivery is at least once, not exactly once.

## API

### Submit an event

`POST /v1/events`

Example request:

```json
{
  "event_type": "payment.succeeded",
  "payload": {
    "payment_id": "pay_123",
    "amount": 500,
    "currency": "INR"
  }
}
```

### Health check

`GET /health`

Returns API and database connectivity status.

### Example responses and errors

All examples target a local API instance running on `http://127.0.0.1:8001`.
Include `-H "X-API-Key: <your-api-key>"` only when `RELAYGRID_API_KEY` is configured.
Responses include an `X-Request-ID` header (echoing a valid incoming `X-Request-ID` or generating a new UUID).

#### Create an event (`POST /v1/events`)

```bash
curl -i -X POST http://127.0.0.1:8001/v1/events \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: pay-123-attempt-1" \
  -H "X-Request-ID: req-001" \
  -d '{"event_type":"payment.succeeded","payload":{"payment_id":"pay_123","amount":500,"currency":"INR"}}'
```

First request returns `202 Accepted` with header `X-Request-ID: req-001`:

```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "event_type": "payment.succeeded",
  "payload": {
    "payment_id": "pay_123",
    "amount": 500,
    "currency": "INR"
  },
  "status": "pending",
  "attempts": 0,
  "created_at": "2026-12-29T05:00:00Z",
  "delivered_at": null,
  "next_attempt_at": null,
  "last_error": null,
  "request_id": "req-001"
}
```

#### Idempotent retry (`POST /v1/events`)

Repeating the same `Idempotency-Key` (valid format: `[A-Za-z0-9._:-]{1,255}`) returns `200 OK` with the original stored event instead of creating a duplicate:

```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "event_type": "payment.succeeded",
  "payload": {
    "payment_id": "pay_123",
    "amount": 500,
    "currency": "INR"
  },
  "status": "pending",
  "attempts": 0,
  "created_at": "2026-12-29T05:00:00Z",
  "delivered_at": null,
  "next_attempt_at": null,
  "last_error": null,
  "request_id": "req-001"
}
```

#### Delivery attempts (`GET /v1/events/{event_id}/attempts`)

```bash
curl -s http://127.0.0.1:8001/v1/events/550e8400-e29b-41d4-a716-446655440000/attempts
```

Returns `200 OK` with an array of `AttemptResponse` records ordered by `attempt_number`:

```json
[
  {
    "id": "7b2f1c9a-3e4d-4a5b-8c6d-1e2f3a4b5c6d",
    "attempt_number": 1,
    "status": "succeeded",
    "started_at": "2026-12-29T05:00:01Z",
    "completed_at": "2026-12-29T05:00:01.142000Z",
    "response_status": 200,
    "error": null,
    "duration_ms": 142,
    "next_retry_at": null
  }
]
```

#### Replay an event (`POST /v1/events/{event_id}/replay`)

Replay creates a **new** event with a new `id` and `request_id` using the original `event_type` and `payload`. It does **not** reuse the original `Idempotency-Key`.

```bash
curl -i -X POST http://127.0.0.1:8001/v1/events/550e8400-e29b-41d4-a716-446655440000/replay
```

Returns `202 Accepted` with the newly created `EventResponse`:

```json
{
  "id": "9f1c2e3d-4a5b-4c6d-8e7f-0a1b2c3d4e5f",
  "event_type": "payment.succeeded",
  "payload": {
    "payment_id": "pay_123",
    "amount": 500,
    "currency": "INR"
  },
  "status": "pending",
  "attempts": 0,
  "created_at": "2026-12-29T05:05:00Z",
  "delivered_at": null,
  "next_attempt_at": null,
  "last_error": null,
  "request_id": "8c3e1b2a-4d5f-4a6b-9c8d-7e6f5a4b3c2d"
}
```

#### Common error responses

- **`401 Unauthorized`** — missing or invalid `X-API-Key` when `RELAYGRID_API_KEY` is set:
  ```json
  { "detail": "Invalid or missing API key" }
  ```
- **`422 Unprocessable Entity`** — invalid `Idempotency-Key` format:
  ```json
  { "detail": "Invalid Idempotency-Key" }
  ```
- **`404 Not Found`** — unknown `event_id` on inspection, attempts, or replay:
  ```json
  { "detail": "Event not found" }
  ```
- **`413 Payload Too Large`** — serialized payload exceeds `MAX_EVENT_PAYLOAD_BYTES`:
  ```json
  { "detail": "Event payload exceeds configured size limit" }
  ```

### Event inspection and replay

| Method | Endpoint | Purpose |
|---|---|---|
| `GET` | `/ready` | Check that the database and event schema are available |
| `GET` | `/v1/events?limit=50&offset=0` | List newest events; supports `status` and `event_type` filters |
| `GET` | `/v1/events/{event_id}` | Inspect an event and its payload |
| `GET` | `/v1/events/{event_id}/attempts` | Inspect delivery attempt history |
| `POST` | `/v1/events/{event_id}/replay` | Create a new event using the original type and payload |
| `GET` | `/v1/audit-logs` | Read security audit entries with bounded pagination and filters |

The audit log records event replay operations in the same transaction as the
new event. Its read-only endpoint accepts `limit` (1–200), `offset`, `action`,
`resource_id`, `occurred_after`, and `occurred_before`. Audit metadata is
allowlisted and contains event identifiers only; event payloads, credentials,
secrets, and destination URLs are not copied into the audit record. PostgreSQL
blocks audit row updates and deletes.

`POST /v1/events` accepts the optional `Idempotency-Key` header. Repeating a
key returns the original event. Requests return `202 Accepted` when persisted
and `200 OK` for a duplicate key. Responses include an `X-Request-ID` header.

When `RELAYGRID_API_KEY` is set, `/v1` endpoints require the matching
`X-API-Key` header. Authentication fails closed: starting the API without a
non-empty `RELAYGRID_API_KEY` fails unless `RELAYGRID_AUTH_DISABLED=true` is
explicitly set for local-only development (with `RELAYGRID_API_KEY` unset).
`POST /webhooks/test` is disabled by default (returning `404`) and is enabled
only when `ENABLE_TEST_WEBHOOK=true`. Local `compose.yaml` enables
`ENABLE_TEST_WEBHOOK=true` so the default worker target works out of the box.
This is single-key protection; tenant isolation and a production identity
system are not implemented. Configure browser origins with
`RELAYGRID_CORS_ORIGINS` as a comma-separated list.
Ingestion rejects event payloads larger than `MAX_EVENT_PAYLOAD_BYTES`
(default 1 MiB).

### Response and error examples

The examples below use the local API address (`http://127.0.0.1:8001`). Add
`-H "X-API-Key: <your-key>"` to `/v1` requests only when `RELAYGRID_API_KEY`
is configured; when it is not set, no API key is required. Every response
carries an `X-Request-ID` header: a valid `X-Request-ID` you send (1-64
letters, digits, `.`, `_`, `:` or `-`) is echoed back, otherwise the API
generates one. For event creation and replay, the same value is stored on
the event and returned as `request_id`.

Create an event:

```bash
curl -i -X POST http://127.0.0.1:8001/v1/events \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: payment-pay_123" \
  -H "X-Request-ID: checkout-req-1" \
  -d '{"event_type":"payment.succeeded","payload":{"payment_id":"pay_123","amount":500,"currency":"INR"}}'
```

A newly persisted event returns `202 Accepted` with an `X-Request-ID`
response header and a body like:

```json
{
  "id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
  "event_type": "payment.succeeded",
  "payload": {
    "payment_id": "pay_123",
    "amount": 500,
    "currency": "INR"
  },
  "status": "pending",
  "attempts": 0,
  "created_at": "2026-12-29T03:00:00Z",
  "delivered_at": null,
  "next_attempt_at": null,
  "last_error": null,
  "request_id": "checkout-req-1"
}
```

`status` starts as `pending` and can later become `processing`, `delivered`,
`retry_scheduled` or `failed` as the worker delivers the event.

#### Idempotent retry

`Idempotency-Key` is optional. When you send one (1-255 letters, digits,
`.`, `_`, `:` or `-`), repeating the request with the same key and an
equivalent `event_type` and JSON `payload` (object key ordering is ignored)
returns `200 OK` with the original event, including its original `id` and
`request_id`. Reusing the same key with a different `event_type` or `payload`
returns `409 Conflict` without modifying the stored event or echoing payload
contents. A malformed key is rejected with `422` and:

```json
{
  "detail": "Invalid Idempotency-Key"
}
```

#### Authentication and validation errors

When `RELAYGRID_API_KEY` is set, a missing or wrong `X-API-Key` returns
`401` with:

```json
{
  "detail": "Invalid or missing API key"
}
```

A body that fails validation, for example a missing `payload`, returns
`422` with FastAPI's field-level detail:

```json
{
  "detail": [
    {
      "type": "missing",
      "loc": ["body", "payload"],
      "msg": "Field required",
      "input": {"event_type": "payment.succeeded"}
    }
  ]
}
```

An event payload larger than `MAX_EVENT_PAYLOAD_BYTES` returns `413` with
`{"detail": "Event payload exceeds configured size limit"}`.

#### Inspect an event and its attempts

```bash
curl http://127.0.0.1:8001/v1/events/3fa85f64-5717-4562-b3fc-2c963f66afa6
curl http://127.0.0.1:8001/v1/events/3fa85f64-5717-4562-b3fc-2c963f66afa6/attempts
```

`GET /v1/events/{event_id}` returns `200` with the same event shape as
creation, reflecting the current `status`, `attempts`, `delivered_at`,
`next_attempt_at` and `last_error`. An unknown id returns `404` with
`{"detail": "Event not found"}`.

`GET /v1/events/{event_id}/attempts` returns `200` with a JSON array of
delivery attempts in attempt order (an empty array before the first
attempt), for example after one failed delivery that will be retried:

```json
[
  {
    "id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
    "attempt_number": 1,
    "status": "retry_scheduled",
    "started_at": "2026-12-29T03:00:05Z",
    "completed_at": "2026-12-29T03:00:06Z",
    "response_status": 503,
    "error": "Destination returned HTTP 503",
    "duration_ms": 812,
    "next_retry_at": "2026-12-29T03:01:06Z"
  }
]
```

Attempt `status` is one of `processing`, `delivered`, `retry_scheduled`,
`failed` or `interrupted`; `response_status`, `error`, `duration_ms` and
`next_retry_at` are `null` when they do not apply.

#### Replay an event

```bash
curl -i -X POST http://127.0.0.1:8001/v1/events/3fa85f64-5717-4562-b3fc-2c963f66afa6/replay
```

Replay returns `202 Accepted` with a **new** event: a different `id`, the
original `event_type` and `payload`, `status` `pending`, `attempts` `0`,
and a fresh `request_id` (also returned in the `X-Request-ID` header). The
new event does not reuse the original event's idempotency key, and the
original event is left unchanged. An unknown id returns `404` with
`{"detail": "Event not found"}`.

## Local development

### Prerequisites

- Python 3.12+
- Node.js 22 and npm
- Docker and Docker Compose
- Git

### Clone the repository

```bash
git clone https://github.com/Raizeo/RelayGrid.git
cd RelayGrid
```

### Configure environment

```bash
cp .env.example .env
```

Set a local PostgreSQL password in `.env`. Local processes use `DATABASE_URL`;
Compose builds its internal connection from the database settings and
`POSTGRES_PASSWORD`. `DELIVERY_URL` selects the worker's single delivery
target. Destination registration and fan-out are not implemented yet.

| Variable | Default | Constraint | Used by |
|---|---|---|---|
| `POSTGRES_PASSWORD` | (set in `.env`) | non-empty | Compose PostgreSQL/API/worker |
| `DATABASE_URL` | local PostgreSQL URL in `.env.example` | required unless `DATABASE_HOST` + `DATABASE_PASSWORD` are set | Local API/worker processes |
| `DATABASE_HOST` / `DATABASE_PORT` | unset / `5432` | `1..65535` for port | Component DB connection |
| `DATABASE_USER` / `DATABASE_NAME` | `relaygrid` / `relaygrid` | non-empty | Component DB connection |
| `RELAYGRID_API_KEY` | unset (no auth) | optional string | API: single-key `X-API-Key` check on `/v1` |
| `RELAYGRID_CORS_ORIGINS` | `http://localhost:3000` | comma-separated origins | API browser origins |
| `MAX_EVENT_PAYLOAD_BYTES` | `1048576` | integer `>= 1024` | API ingestion size limit |
| `DELIVERY_URL` | `http://127.0.0.1:8001/webhooks/test` | `http://` or `https://` URL | Worker single delivery target |
| `ALLOW_INSECURE_HTTP_DESTINATIONS` | `false` | boolean (`true`/`false`) | Allow `http://` outbound delivery targets (local dev only) |
| `DELIVERY_ALLOWED_HOSTS` | empty | comma-separated `host`, `host:port`, IP, or CIDR | Explicit allowlist bypassing private-IP SSRF blocks |
| `DELIVERY_TIMEOUT_SECONDS` | `10` | finite number `>= 0.1` | Worker HTTP timeout |
| `DELIVERY_MAX_RESPONSE_BYTES` | `65536` | integer `>= 0` | Worker response drain cap (bytes) |
| `PROCESSING_LEASE_SECONDS` | `60` | finite number `>= DELIVERY_TIMEOUT_SECONDS + 1` | Worker claim lease |
| `MAX_DELIVERY_ATTEMPTS` | `5` | integer `>= 1` | Worker retry cap |
| `WORKER_BATCH_SIZE` | `10` | integer `>= 1` | Worker claim batch size |
| `EVENT_RETENTION_DAYS` | `30` | integer `0..36500`; `0` disables cleanup | Worker terminal event retention |
| `EVENT_RETENTION_BATCH_SIZE` | `100` | integer `1..10000` | Maximum terminal events deleted per cleanup transaction |
| `EVENT_RETENTION_INTERVAL_SECONDS` | `60` | finite number `>= 1` | Worker cleanup interval |
| `WORKER_CONCURRENCY` | `4` | integer `>= 1` | Worker thread pool size |
| `WORKER_POLL_INTERVAL` | `2` | finite number `>= 0.1` | Worker idle poll interval (seconds) |
| `RETRY_BACKOFF_BASE_SECONDS` | `2` | finite number `>= 0.1` | Worker retry backoff base |
| `RETRY_BACKOFF_MAX_SECONDS` | `300` | finite number `>= RETRY_BACKOFF_BASE_SECONDS` | Worker retry backoff cap |
| `DB_POOL_SIZE` | `5` | integer `>= 1` | SQLAlchemy pool size |
| `DB_MAX_OVERFLOW` | `10` | integer `>= 0` | SQLAlchemy pool overflow |
| `DB_POOL_RECYCLE_SECONDS` | `1800` | integer `>= 0` | SQLAlchemy connection recycle (seconds) |
| `LOG_LEVEL` | `INFO` | `CRITICAL`, `ERROR`, `WARNING`, `INFO`, `DEBUG`, `NOTSET` | API and worker structured logs |

All backend settings are validated once at startup in `app/settings.py`; invalid types, out-of-range values, or missing database configuration fail immediately with an error naming the setting. Tracing variables (`OTEL_*`) are documented under [Tracing](#tracing). Metrics variables (`METRICS_ENABLED`, `WORKER_METRICS_*`) are documented under [Observability and Metrics](#observability-and-metrics).

### Terminal event retention

Workers periodically delete delivered and failed events whose terminal timestamp
is older than `EVENT_RETENTION_DAYS`, in batches of at most
`EVENT_RETENTION_BATCH_SIZE`. Delivered events age from `delivered_at`; failed
events age from their latest completed delivery attempt. Legacy terminal rows
without the corresponding timestamp fall back to `created_at`. Pending,
retry-scheduled, and processing events are never eligible. PostgreSQL workers
lock candidate event rows with `FOR UPDATE SKIP LOCKED`, so concurrent cleanup
workers take separate batches without holding locks while sending deliveries.
Deleting an event also deletes its delivery attempts. Its idempotency key is
kept for the same retention period and becomes reusable when the event is
deleted; clients should avoid reusing keys inside that period. Set
`EVENT_RETENTION_DAYS=0` to disable cleanup. This feature adds no schema
migration.

### Install dependencies

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Start PostgreSQL

```bash
docker compose up -d postgres
```

To run the API, worker, and PostgreSQL together in containers, use
`docker compose up --build -d` instead. The API listens on `127.0.0.1:8001`.

Compose applies the idempotent additive migration before starting the API. For
local processes, apply it before starting the API or worker:

```bash
python -m app.db.migrate
```

The migration adds event correlation and idempotency fields plus delivery
attempt history. It does not drop or rewrite event payloads.

### Start the API

```bash
uvicorn app.receiver.main:app --reload --port 8001
```

### Start the worker

In another terminal:

```bash
source .venv/bin/activate
python -m app.worker.main
```

### Run the tests

```bash
pytest
```

This runs on SQLite and skips the tests that need PostgreSQL. They cover the
migration, row locks, and requests at the same time. See
[CONTRIBUTING.md](CONTRIBUTING.md#tests) for how to run them.
### Start the frontend

In another terminal:

```bash
cd frontend
npm ci
npm run dev
```

Open <http://localhost:3000>. The local API is available at `http://127.0.0.1:8001`.

Check API and database health with:

```bash
curl -fsS http://127.0.0.1:8001/health
curl -fsS http://127.0.0.1:8001/ready
```

### Run checks

From the repository root:

```bash
ruff check app tests
pytest
```

The default test suite runs with SQLite. Tests marked `postgres` are skipped unless `TEST_DATABASE_URL` is set; see [CONTRIBUTING.md](CONTRIBUTING.md#tests) for PostgreSQL-backed checks.

To check that the production Compose stack starts, delivers and survives a
restart, run the smoke test. It needs Docker with Compose 2.24.4 or newer,
`curl` and `python3`:

```bash
scripts/compose_smoke.sh
```

It runs under its own Compose project with throwaway secrets, so it does not
touch a running local stack. It starts PostgreSQL, the API (which applies the
migrations first), the worker and a local test destination from an empty
volume, then:

1. checks that every migration is applied and the API is ready;
2. sends one event and waits until the destination receives it and the
   attempt is recorded;
3. stops and restarts the stack on the same volume, and checks that the event
   and its attempts are unchanged.

The project and its volume are removed afterwards, whether it passes or fails.
On failure it prints each service's logs with the secrets masked. CI runs it in
the `Compose smoke test` job of the Docker workflow.

For frontend checks, from `frontend/`:

```bash
npm ci
npm run lint
npx tsc --noEmit
npm run build
```

## Roadmap

The maintained list of completed and planned work is in [ROADMAP.md](ROADMAP.md). The roadmap is not a guarantee that a listed feature is already available.

## Delivery Semantics

RelayGrid is being designed around **at-least-once delivery**.

Webhook consumers should implement idempotent processing because retries can result in duplicate requests.

Exactly-once HTTP delivery is not guaranteed.

Worker claims use PostgreSQL row locks and a processing lease. Retryable network
failures and HTTP `408`, `425`, `429`, and `5xx` responses use exponential
backoff with jitter, honoring valid upstream `Retry-After` headers (delay-seconds
or HTTP-date, capped by `RETRY_AFTER_MAX_SECONDS`, default `86400`s) when later
than the computed backoff. Other non-`2xx` responses are treated as permanent
failures. A worker crash after the receiver accepted an HTTP request but before
RelayGrid committed the result can cause a duplicate attempt.

The worker supports bounded concurrent deliveries through
`WORKER_CONCURRENCY` (default `4`). Each claimed row is locked and committed
before any outbound network request begins.

## Tracing

RelayGrid can send OpenTelemetry traces. One trace shows the request that created
an event, the worker that claimed it, and every delivery attempt, even hours later:

```text
POST /v1/events          the request, in relaygrid-api
└─ relaygrid.accept      the event is stored
   ├─ relaygrid.claim    a worker takes it, in relaygrid-worker
   └─ relaygrid.deliver  one attempt, with its number and outcome
      └─ POST            the request to the destination
```

Tracing is off until an endpoint is set. Without one there are no spans, and no
trace data in the database or in outbound requests. To try it with Jaeger:

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318 docker compose --profile tracing up --build -d
```

Then send an event and open <http://127.0.0.1:16686>. For the API and the worker
as local processes, start only `jaeger` with that profile, and set the endpoint in
`.env` to `http://127.0.0.1:4318`.

| Variable | Meaning |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Address of a collector that takes OTLP over HTTP. Turns tracing on |
| `OTEL_EXPORTER_OTLP_HEADERS` | Headers for the collector, such as an access token |
| `OTEL_TRACES_SAMPLER`, `OTEL_TRACES_SAMPLER_ARG` | `parentbased_traceidratio` and `0.1` keep a tenth of the traces. The API decides, and the worker follows |
| `OTEL_SERVICE_NAME` | A name instead of `relaygrid-api` or `relaygrid-worker` |
| `OTEL_SDK_DISABLED` | `true` turns tracing off |

- **Trace context** is the standard W3C `traceparent` header. The API continues the
  trace of a caller that sends one, and the worker sends one to the destination.
  It is stored with the event in `events.traceparent`. `tracestate` and `baggage`
  are not stored or sent on. `X-Request-ID` is not a trace ID and works as before.
  A replay starts a trace of its own, with a link to the original event.
- **Private data** stays in RelayGrid. Only the attributes listed in
  `app/telemetry.py` are exported: no payloads, event types, keys, URLs, queries or
  error messages. The ID of the event is exported, so you can find its trace.
- **If the collector is down,** spans are dropped and the log says so. Events are
  accepted and delivered as before.

## Observability and Metrics

RelayGrid exposes Prometheus-compatible text metrics (`text/plain; version=0.0.4`) from both processes so operators can monitor ingestion, HTTP latency, and webhook delivery without adding high-cardinality labels.

### Scrape Targets

| Process | Default Local URL | Container Address | Configuration |
|---|---|---|---|
| API (`app.receiver.main`) | `http://127.0.0.1:8001/metrics` | `http://api:8000/metrics` | `METRICS_ENABLED` (`true` by default; `false` returns `404`) |
| Worker (`app.worker.main`) | `http://127.0.0.1:9000/metrics` | `http://worker:9000/metrics` | `METRICS_ENABLED`, `WORKER_METRICS_HOST` (`127.0.0.1` local, `0.0.0.0` in Compose), `WORKER_METRICS_PORT` (`9000` by default; `0` disables the server), `QUEUE_METRICS_REFRESH_SECONDS` (`15` by default) |

Both `/metrics` endpoints are unauthenticated, including when `RELAYGRID_API_KEY` protects the API routes. Expose them only on trusted or internal networks; the Compose host bindings default to loopback, while the worker endpoint is also reachable by containers on the Compose network. Restrict access with network policy, firewall rules, or a private scrape network when deploying outside this local setup.

Example `prometheus.yml` scrape configuration:

```yaml
scrape_configs:
  - job_name: relaygrid-api
    static_configs:
      - targets: ["127.0.0.1:8001"] # or ["api:8000"] inside Docker Compose
  - job_name: relaygrid-worker
    static_configs:
      - targets: ["127.0.0.1:9000"] # or ["worker:9000"] inside Docker Compose
```

### Exposed Metrics

All labels are strictly bounded. Event IDs, request IDs, destination URLs, payloads, and `event_type` values are never emitted as labels.

| Metric | Type | Unit | Labels | Description |
|---|---|---|---|---|
| `relaygrid_events_ingested_total` | Counter | events | `outcome` (`accepted`, `duplicate`, `conflict`, `rejected`, `error`) | Event ingestion requests by outcome |
| `relaygrid_events_replayed_total` | Counter | events | `outcome` (`accepted`, `not_found`) | Event replay requests by outcome |
| `relaygrid_http_requests_total` | Counter | requests | `method`, `route`, `status_code` | Total API HTTP requests using FastAPI route templates (`unmatched` for unknown paths) |
| `relaygrid_http_request_duration_seconds` | Histogram | seconds | `method`, `route` | API HTTP request latency |
| `relaygrid_worker_events_claimed_total` | Counter | events | `claim_type` (`fresh`, `reclaimed`) | Events claimed by the worker for delivery |
| `relaygrid_delivery_attempts_total` | Counter | attempts | `outcome` (`delivered`, `retry_scheduled`, `failed`, `interrupted`) | Delivery attempts by outcome |
| `relaygrid_events_exhausted_total` | Counter | events | — | Events marked `failed` after exhausting delivery attempts during lease recovery |
| `relaygrid_delivery_duration_seconds` | Histogram | seconds | `outcome` (`delivered`, `retry_scheduled`, `failed`) | Outbound webhook delivery latency |
| `relaygrid_worker_delivery_errors_total` | Counter | errors | — | Unexpected exceptions raised by worker delivery tasks |
| `relaygrid_queue_events` | Gauge | events | `status` (`pending`, `retry_scheduled`, `processing`, `failed`) | Current queue depth by event state |
| `relaygrid_queue_oldest_due_age_seconds` | Gauge | seconds | `status` (`pending`, `retry_scheduled`, `processing`, `failed`) | Age of the oldest due pending or scheduled retry event per status; zero when none is due |
| `relaygrid_expired_leases_count` | Gauge | events | — | Processing events older than `PROCESSING_LEASE_SECONDS` |

Queue gauges are refreshed by worker replicas at most once per `QUEUE_METRICS_REFRESH_SECONDS`; `/metrics` reads the cached values and does not query PostgreSQL. Replicas report the same shared queue independently, so aggregate with `max()` rather than `sum()` when scraping multiple workers. Failed refreshes retain the last successful values.

## Contributing

Contributions, bug reports, and suggestions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) for setup, checks, and the contribution workflow. Browse [open GitHub issues](https://github.com/Raizeo/RelayGrid/issues) to find work or report a problem.

## License

MIT License — see `LICENSE` for details.

---

## Project Resources

| Resource | Description |
|---|---|
| [Roadmap](ROADMAP.md) | Development milestones and planned features |
| [Contributing](CONTRIBUTING.md) | Guidelines for contributing |
| [Security](SECURITY.md) | Vulnerability reporting policy |
| [Code of Conduct](CODE_OF_CONDUCT.md) | Community standards |
| [Changelog](CHANGELOG.md) | Project development history |
| [Support](SUPPORT.md) | Getting help with RelayGrid |
| [License](LICENSE) | MIT License |

## Community

Contributions, bug reports, feature suggestions, and discussions are welcome.

Please read [CONTRIBUTING.md](CONTRIBUTING.md) before submitting a pull request.
