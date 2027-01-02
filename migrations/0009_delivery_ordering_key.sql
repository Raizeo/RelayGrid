-- Additive migration enabling ordered delivery per (destination_key, ordering_key) (issue #161).
-- Preserves existing unordered behavior for all rows where ordering_key IS NULL.

CREATE SEQUENCE IF NOT EXISTS events_ordering_seq;

ALTER TABLE events
    ADD COLUMN IF NOT EXISTS destination_key varchar(255) NOT NULL DEFAULT 'default',
    ADD COLUMN IF NOT EXISTS ordering_key varchar(128),
    ADD COLUMN IF NOT EXISTS ordering_seq bigint,
    ADD COLUMN IF NOT EXISTS ordering_released_at timestamptz;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'ck_events_ordering_key_format'
    ) THEN
        ALTER TABLE events
            ADD CONSTRAINT ck_events_ordering_key_format CHECK (
                ordering_key IS NULL
                OR ordering_key ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$'
            );
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS ix_events_ordering_group
    ON events (destination_key, ordering_key, ordering_seq, created_at, id)
    WHERE ordering_key IS NOT NULL;
