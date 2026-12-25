# RelayGrid architecture audit

Audit date: 2026-12-25
Branch: `feat/durable-delivery`

This report records confirmed behaviour in the repository at the start of the
engineering pass. Items marked as risks are not asserted to be active defects.

## Baseline

- Python: 3 tests passed before changes. Ruff found duplicate `BaseModel` and
  `Field` imports in the pre-existing edit to `app/receiver/main.py`.
- Frontend: ESLint completed with 9 warnings and no errors; Next.js production
  build completed.
- Docker: `docker compose ps` could not reach `/var/run/docker.sock` in this
  environment, so container health was not observable.
- PostgreSQL: a read-only `SELECT 1` connection check failed. No database writes
  or schema changes were attempted.
- Working tree: one pre-existing tracked modification in
  `app/receiver/main.py`; ignored `.env`, `.venv`, and tool caches were present.

## Prioritized findings

| Priority | Finding and evidence | Consequence | Recommended action |
| --- | --- | --- | --- |
| P1 | Worker marks events `processing` and increments attempts before the HTTP call, but has no lease or recovery path (`app/worker/main.py`). | A worker crash can leave an event permanently stuck. | Persist a processing lease, claim due work atomically, and recover stale work. Implemented in this pass. |
| P1 | Ingestion has no idempotency key or unique constraint (`app/receiver/main.py`, `app/db/models.py`). | Client retries after an ambiguous response can create duplicate events. | Add a request key and database uniqueness; implement an additive migration. Implemented in this pass. |
| P1 | Event processing has no persisted attempt rows; only an event-wide count and latest error exist (`app/db/models.py`). | Operators cannot tell which HTTP status or attempt caused an outcome. | Add per-attempt timestamps, status, response code, error, latency, and retry time. Implemented in this pass. |
| P1 | All `/v1` endpoints are unauthenticated in the original application; event list/detail would expose payloads without an authorization boundary. | Anyone able to reach the API can ingest or inspect event data. | Configure `RELAYGRID_API_KEY` for single-key protection. Tenant isolation and production identity management remain unimplemented. |
| P1 | Worker posts to one hardcoded local URL and does not support destination records (`app/worker/main.py`). | The system cannot route production events to customer endpoints or isolate endpoint failures. | Add authenticated destination management, fan-out deliveries, signing, and outbound network restrictions. Still open. |
| P1 | Outbound URL redirects and private-network destinations are not constrained in the original worker. | When destinations become user-configurable this is an SSRF path; current hardcoded URL limits exposure to the configured worker target. | Enforce destination validation at registration and connection time, disable redirects, and defend against DNS rebinding. Still open. |
| P2 | The example sender targeted `/webhooks/payments`, which the receiver did not expose (`app/sender/main.py`, `app/receiver/main.py`). | The supplied sender could not submit events to the ingestion API. | Point the sender at `/v1/events`, use the event schema, and support idempotency and configured API keys. Implemented in this pass. |
| P2 | The worker has no cross-process PostgreSQL validation in the available environment. | SQLite tests cannot prove `SKIP LOCKED` behavior or prevent concurrent claim regressions. | Run integration tests against PostgreSQL. Bounded concurrency, randomized retry, and graceful stop are implemented; PostgreSQL concurrency validation remains open. |
| P2 | No migrations, API list/detail/replay routes, or readiness endpoint existed. | Schema evolution and operations required manual knowledge; persisted events could not be inspected or replayed through the API. | Add an idempotent additive migration and versioned event endpoints. Implemented in this pass; PostgreSQL application is not verified in this environment. |
| P2 | Docker image build and service health could not be executed because the Docker socket is unavailable. | Compose syntax can be checked, but container startup and dependency health are not proven. | Add an API/worker image, migration startup, and health checks. Implemented in this pass; runtime verification is still open. |
| P2 | The dashboard uses fixtures and simulated actions (`frontend/src/lib/mock-data.ts`, `frontend/src/components/dashboard-pages.tsx`). | Displayed activity and destination state do not represent the backend. | Connect views incrementally and label anything remaining as sample data. Events are the first integration target. |
| P2 | Frontend lint emitted 9 warnings in `app-shell.tsx` and `dashboard-pages.tsx`. | Dead imports and full-page navigation reduce maintainability. | Remove unused imports and use the App Router navigation API. Still open. |
| P3 | There is no dependency audit job, benchmark, metrics endpoint, or tracing setup in tracked project files. | Regressions, security exposure, and performance limits are not measured automatically. | Add dependency checks, metrics, tracing, and a repeatable workload once the core service is operable. The CI workflow now runs tests, lint, and frontend build. |
| P3 | `README.md` referenced `.env.example`, but no such tracked file existed. | New developers could not follow the documented setup as written. | Add a safe environment template and document migration/setup. Implemented in this pass. |

## Delivery guarantees and remaining limits

The worker provides at-least-once HTTP attempts. If a worker sends a request and
crashes before committing the response, lease recovery can send the same event
again. Consumers must make handlers idempotent. Exactly-once delivery is not
claimed.

Delivery currently targets one configured URL, with no destination fan-out or
per-destination signing. An API key is enforced only when `RELAYGRID_API_KEY`
is configured. This is single-key access control, not tenant isolation. The
backend does not yet enforce payload byte limits, rate limits, or audit policy.
The retry and lease implementation has SQLite unit coverage; PostgreSQL
concurrency, migration application, and performance have not been validated
because the configured database and Docker daemon were unavailable.
