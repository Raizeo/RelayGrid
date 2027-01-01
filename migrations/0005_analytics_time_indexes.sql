-- Additive migration: time-range indexes for GET /v1/analytics/summary.
-- The migration runner uses a transaction, so CONCURRENTLY is not available and
-- writes to each table wait while its index is built. On a large database,
-- first create the same indexes by hand with CREATE INDEX CONCURRENTLY, and
-- this file will then skip them.
CREATE INDEX IF NOT EXISTS ix_events_created_at ON events (created_at);
CREATE INDEX IF NOT EXISTS ix_delivery_attempts_started_at ON delivery_attempts (started_at);
