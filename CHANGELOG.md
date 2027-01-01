# Changelog

All notable changes to RelayGrid will be documented here.

The project is currently under active development.

## [Unreleased]

### Added
- Indexes on `events.created_at` and `delivery_attempts.started_at` (migration
  `0005_analytics_time_indexes.sql`).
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

### Changed
- `GET /v1/analytics/summary` aggregates in SQL and no longer loads event or
  attempt rows into memory. `p95_latency_ms` is now interpolated
  (`percentile_cont`) instead of being the nearest observed duration.
