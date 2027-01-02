-- Additive migration: idempotent single-event replay. Replay keys have a column of
-- their own, so they never match or collide with the keys of ingested events.
-- replay_source_id is the event that the key was used for. It has no foreign key,
-- because retention may delete that event before its replay.
ALTER TABLE events ADD COLUMN IF NOT EXISTS replay_idempotency_key varchar(255);
ALTER TABLE events ADD COLUMN IF NOT EXISTS replay_source_id uuid;
CREATE UNIQUE INDEX IF NOT EXISTS ix_events_replay_idempotency_key
    ON events (replay_idempotency_key) WHERE replay_idempotency_key IS NOT NULL;
