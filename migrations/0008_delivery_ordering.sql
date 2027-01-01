ALTER TABLE events ADD COLUMN IF NOT EXISTS ordering_key varchar(255);
ALTER TABLE events ADD COLUMN IF NOT EXISTS ordering_released_at timestamptz;
CREATE INDEX IF NOT EXISTS ix_events_ordering_key_created_id
    ON events (ordering_key, created_at, id) WHERE ordering_key IS NOT NULL;

ALTER TABLE audit_logs DROP CONSTRAINT IF EXISTS ck_audit_logs_action;
ALTER TABLE audit_logs DROP CONSTRAINT IF EXISTS audit_logs_action_check;
ALTER TABLE audit_logs ADD CONSTRAINT ck_audit_logs_action CHECK (
    action IN (
        'event.replayed', 'ordering.predecessor_released', 'destination.created',
        'destination.updated', 'destination.deleted', 'secret.rotated', 'api_key.revoked'
    )
);
