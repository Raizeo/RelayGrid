-- No event foreign key: this record must survive the deletion of its event.
CREATE TABLE IF NOT EXISTS idempotency_tombstones (
    idempotency_key varchar(255) PRIMARY KEY,
    event_id uuid NOT NULL,
    event_type varchar(255) NOT NULL,
    schema_version integer,
    request_fingerprint varchar(64) NOT NULL,
    status varchar(30) NOT NULL,
    archived_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_idempotency_tombstones_expires_at
    ON idempotency_tombstones (expires_at);
