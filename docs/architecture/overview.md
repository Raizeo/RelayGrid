# RelayGrid Architecture Overview

RelayGrid is a durable webhook delivery platform built around two Python processes sharing a PostgreSQL 16 database, with a Next.js operational console.

## System Topology

```mermaid
flowchart LR
    Caller["Event Producer"] -->|"POST /v1/events"| API["FastAPI Ingestion API"]
    API -->|"Persist event + traceparent"| DB[("PostgreSQL 16")]
    Worker["Delivery Worker"] -->|"FOR UPDATE SKIP LOCKED"| DB
    Worker -->|"HTTP POST (bounded response drain)"| Target["Webhook Destination"]
    Worker -->|"Record attempt & next state"| DB
    Console["Next.js Console"] -->|"GET/POST /v1/events"| API
    Prom["Prometheus"] -->|"GET /metrics"| API
    Prom -->|"GET /metrics"| Worker
    API -.->|"OTLP HTTP (optional)"| Jaeger["Jaeger / OTLP Collector"]
    Worker -.->|"OTLP HTTP (optional)"| Jaeger
```

## Components

| Component | Path | Responsibility |
| --- | --- | --- |
| Ingestion & Inspection API | `app/receiver/main.py` | Validates requests, enforces authentication and payload limits, persists events idempotently, serves inspection and replay routes, exposes `/health`, `/ready`, and `/metrics`. |
| Delivery Worker | `app/worker/main.py` | Claims due or lease-expired events, executes bounded outbound HTTP deliveries concurrently, records per-attempt outcomes, and schedules retries. |
| Database Layer | `app/db/` | SQLAlchemy engine, ORM models (`Event`, `DeliveryAttempt`), and SQL migration runner (`python -m app.db.migrate`). |
| Observability | `app/metrics.py`, `app/telemetry.py` | Bounded-cardinality Prometheus metrics and opt-in OpenTelemetry tracing with an explicit attribute allowlist. |
| Example Sender | `app/sender/main.py` | Minimal client demonstrating idempotent event submission. |
| Dashboard | `frontend/` | Next.js + React + TypeScript operational console (Events integrates with live API; other views remain clearly marked prototypes pending backend APIs). |

## Event Lifecycle State Machine

```mermaid
stateDiagram-v2
    [*] --> pending: POST /v1/events
    pending --> processing: Worker claim (attempts + 1)
    retry_scheduled --> processing: Worker claim when due
    processing --> delivered: HTTP 2xx
    processing --> retry_scheduled: Retryable error & attempts < MAX_ATTEMPTS
    processing --> failed: Non-retryable 3xx/4xx or attempts == MAX_ATTEMPTS
    processing --> processing: Lease expired & attempts < MAX_ATTEMPTS (attempt marked interrupted)
    processing --> failed: Lease expired & attempts >= MAX_ATTEMPTS
    delivered --> [*]
    failed --> [*]
```

Note: Replaying an event via `POST /v1/events/{id}/replay` creates a **new** `pending` event rather than mutating the original terminal event.

## Delivery Semantics

RelayGrid provides **at-least-once** HTTP delivery:

- Events are durably committed to PostgreSQL before the API returns `202 Accepted`.
- Workers claim rows and commit `status='processing'` + `processing_started_at` **before** issuing outbound HTTP requests.
- If a worker crashes after the destination accepts the request but before committing the delivery outcome, lease recovery will reclaim and resend the event.
- Downstream webhook consumers must handle duplicate deliveries idempotently.

## Known Architectural Limits

- Outbound delivery currently targets a single configured `DELIVERY_URL`; persistent multi-destination routing and HMAC signing are tracked in open roadmap issues (#9, #13).
- Authentication currently uses a single shared `RELAYGRID_API_KEY`; tenant isolation and scoped credentials are tracked in #14.
- Replay operations are recorded in the append-only audit log; destination and credential audit actions can be added when those APIs land.
- Rate limiting (#10) and event retention (#28) are planned next steps.
