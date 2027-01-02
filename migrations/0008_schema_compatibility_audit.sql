ALTER TABLE event_schema_versions
    ADD COLUMN IF NOT EXISTS compatibility_mode varchar(16) NOT NULL DEFAULT 'BACKWARD';
ALTER TABLE event_schema_versions
    DROP CONSTRAINT IF EXISTS ck_event_schema_versions_compatibility_mode;
ALTER TABLE event_schema_versions
    ADD CONSTRAINT ck_event_schema_versions_compatibility_mode
    CHECK (compatibility_mode IN ('BACKWARD', 'FORWARD', 'FULL', 'NONE'));

ALTER TABLE audit_logs DROP CONSTRAINT IF EXISTS audit_logs_action_check;
ALTER TABLE audit_logs DROP CONSTRAINT IF EXISTS ck_audit_logs_action;
ALTER TABLE audit_logs
    ADD CONSTRAINT ck_audit_logs_action CHECK (
        action IN (
            'event.replayed',
            'destination.created',
            'destination.updated',
            'destination.deleted',
            'secret.rotated',
            'api_key.revoked',
            'schema.version_created',
            'schema.version_activated'
        )
    );

ALTER TABLE audit_logs DROP CONSTRAINT IF EXISTS ck_audit_logs_metadata;
ALTER TABLE audit_logs
    ADD CONSTRAINT ck_audit_logs_metadata CHECK (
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
            OR (
                action IN ('schema.version_created', 'schema.version_activated')
                AND metadata ?& ARRAY['schema_id', 'version']
                AND metadata - ARRAY['schema_id', 'version'] = '{}'::jsonb
                AND jsonb_typeof(metadata->'schema_id') = 'string'
                AND length(metadata->>'schema_id') BETWEEN 1 AND 255
                AND jsonb_typeof(metadata->'version') = 'string'
                AND metadata->>'version' ~ '^[1-9][0-9]*$'
            )
            OR (
                action NOT IN (
                    'event.replayed',
                    'schema.version_created',
                    'schema.version_activated'
                )
                AND metadata = '{}'::jsonb
            )
        )
    );
