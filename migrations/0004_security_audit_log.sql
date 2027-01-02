CREATE TABLE IF NOT EXISTS audit_logs (
    id uuid PRIMARY KEY,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    action varchar(64) NOT NULL CHECK (
        action = 'event.replayed'
        OR action = 'destination.created'
        OR action = 'destination.updated'
        OR action = 'destination.deleted'
        OR action = 'secret.rotated'
        OR action = 'api_key.revoked'
    ),
    resource_type varchar(64) NOT NULL,
    resource_id varchar(255) NOT NULL,
    actor_id varchar(255),
    request_id varchar(64),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT ck_audit_logs_metadata CHECK (
        jsonb_typeof(metadata) = 'object' AND (
            (
                action = 'event.replayed'
                AND metadata ?& ARRAY['original_event_id', 'replayed_event_id']
                AND metadata - ARRAY['original_event_id', 'replayed_event_id'] = '{}'::jsonb
                AND jsonb_typeof(metadata->'original_event_id') = 'string'
                AND jsonb_typeof(metadata->'replayed_event_id') = 'string'
                AND resource_id::uuid IS NOT NULL
                AND (metadata->>'original_event_id')::uuid IS NOT NULL
                AND (metadata->>'replayed_event_id')::uuid IS NOT NULL
            )
            OR (action <> 'event.replayed' AND metadata = '{}'::jsonb)
        )
    )
);
CREATE INDEX IF NOT EXISTS ix_audit_logs_occurred_at_id ON audit_logs (occurred_at DESC, id);
CREATE INDEX IF NOT EXISTS ix_audit_logs_resource ON audit_logs (resource_type, resource_id);
CREATE OR REPLACE RULE audit_logs_no_update AS ON UPDATE TO audit_logs DO INSTEAD NOTHING;
CREATE OR REPLACE RULE audit_logs_no_delete AS ON DELETE TO audit_logs DO INSTEAD NOTHING;
