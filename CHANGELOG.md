# Changelog

All notable changes to RelayGrid will be documented here.

The project is currently under active development.

## [Unreleased]

### Added
- SHA-256 digest of every event payload, checked on inspection and replay.
- Initial FastAPI webhook ingestion endpoint.
- Versioned payload schemas with a backward compatibility check, optional validation at ingestion, and the schema version stored on each event.
- PostgreSQL-backed event persistence.
- SQLAlchemy database integration.
- Background webhook delivery worker.
- Basic exponential retry scheduling.
- Docker Compose PostgreSQL environment.
- PostgreSQL tests for the migration, concurrent claims, and idempotency keys.
- OpenTelemetry traces from the request to every delivery attempt, off by default.
- Optional `Idempotency-Key` on `POST /v1/events/{event_id}/replay`.
- `event_duplicate` and `event_idempotency_conflict` logs, and ingestion outcome metrics that exist from startup.
- Optional HMAC-SHA256 signing of outbound deliveries (`DELIVERY_SIGNING_SECRET`).
- Leader election between workers: one of them cleans up old events and refreshes the queue metrics (`WORKER_LEADER_ELECTION_ENABLED`, `WORKER_MAINTENANCE_LEASE_SECONDS`, `relaygrid_worker_is_leader`).
- Operator commands (`python -m app.ops`) to look at the queue and release expired leases without the API.

### Fixed
- Retries with `-0.0` or numbers from `1e16` up no longer return `409 Conflict` on PostgreSQL.
