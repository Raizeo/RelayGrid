-- Additive migration: the due events of each event type, oldest first, so that the
-- worker can take turns between event types without reading through a backlog.
CREATE INDEX IF NOT EXISTS ix_events_fair_queue
    ON events (event_type, created_at, id)
    WHERE status = 'pending' OR status = 'retry_scheduled';
