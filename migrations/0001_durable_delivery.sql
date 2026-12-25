-- Additive migration for databases created by RelayGrid's original schema.
-- This file is applied transactionally by app.db.migrate.
CREATE TABLE IF NOT EXISTS events (
    id uuid PRIMARY KEY,
    event_type varchar(255) NOT NULL,
    payload jsonb NOT NULL,
    status varchar(30) NOT NULL DEFAULT 'pending',
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz,
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    delivered_at timestamptz
);
CREATE INDEX IF NOT EXISTS ix_events_event_type ON events (event_type);
CREATE INDEX IF NOT EXISTS ix_events_status ON events (status);

ALTER TABLE events ADD COLUMN IF NOT EXISTS idempotency_key varchar(255);
ALTER TABLE events ADD COLUMN IF NOT EXISTS request_id varchar(64);
ALTER TABLE events ADD COLUMN IF NOT EXISTS processing_started_at timestamptz;
CREATE UNIQUE INDEX IF NOT EXISTS ix_events_idempotency_key
    ON events (idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_events_request_id ON events (request_id);
CREATE INDEX IF NOT EXISTS ix_events_delivery_queue
    ON events (status, next_attempt_at, created_at);
UPDATE events
SET processing_started_at = now() - interval '2 minutes'
WHERE status = 'processing' AND processing_started_at IS NULL;

CREATE TABLE IF NOT EXISTS delivery_attempts (
    id uuid PRIMARY KEY,
    event_id uuid NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    attempt_number integer NOT NULL,
    status varchar(30) NOT NULL DEFAULT 'processing',
    started_at timestamptz NOT NULL,
    completed_at timestamptz,
    response_status integer,
    error text,
    duration_ms integer,
    next_retry_at timestamptz,
    CONSTRAINT uq_delivery_attempt_event_number UNIQUE (event_id, attempt_number)
);
CREATE INDEX IF NOT EXISTS ix_delivery_attempts_event_id ON delivery_attempts (event_id);
