-- Composite indexes for supported event and delivery-attempt list queries.
-- Applied transactionally by app.db.migrate (so CONCURRENTLY is not used).
-- All-ASC B-tree indexes serve both ASC forward scans and DESC backward scans.
CREATE INDEX IF NOT EXISTS ix_events_created_at_id
    ON events (created_at, id);
CREATE INDEX IF NOT EXISTS ix_events_status_created_at_id
    ON events (status, created_at, id);
CREATE INDEX IF NOT EXISTS ix_events_attempts_created_at_id
    ON events (attempts, created_at, id);

CREATE INDEX IF NOT EXISTS ix_delivery_attempts_started_at_attempt_number_id
    ON delivery_attempts (started_at, attempt_number, id);
CREATE INDEX IF NOT EXISTS ix_delivery_attempts_status_started_at_attempt_number_id
    ON delivery_attempts (status, started_at, attempt_number, id);
