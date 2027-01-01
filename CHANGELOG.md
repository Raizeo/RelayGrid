# Changelog

All notable changes to RelayGrid will be documented here.

The project is currently under active development.

## [Unreleased]

### Added
- Fair claiming: due events of different event types take turns, and expired leases are claimed first.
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
- Optional HMAC-SHA256 signing of outbound deliveries (`DELIVERY_SIGNING_SECRET`).
