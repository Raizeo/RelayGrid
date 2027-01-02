-- Additive migration: SHA-256 of the canonical JSON payload, to detect changes
-- made to stored events. NULL for events accepted before this column existed.
ALTER TABLE events ADD COLUMN IF NOT EXISTS payload_sha256 varchar(64);
