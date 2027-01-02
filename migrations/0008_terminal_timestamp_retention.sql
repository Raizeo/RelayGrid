-- Additive migration for indexed terminal event retention timestamps (issue #212).
-- Does not lock or rewrite existing rows; use app.worker.main.backfill_terminal_at()
-- to populate legacy terminal rows in bounded SKIP LOCKED batches.

ALTER TABLE events
    ADD COLUMN IF NOT EXISTS terminal_at timestamptz;

CREATE INDEX IF NOT EXISTS ix_events_terminal_retention
    ON events (terminal_at, id)
    WHERE (status = 'delivered' OR status = 'failed') AND terminal_at IS NOT NULL;
