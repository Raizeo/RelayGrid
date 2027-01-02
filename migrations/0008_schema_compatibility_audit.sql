ALTER TABLE event_schema_versions
    ADD COLUMN IF NOT EXISTS compatibility_mode varchar(16);
UPDATE event_schema_versions
SET compatibility_mode = 'BACKWARD'
WHERE compatibility_mode IS NULL;
ALTER TABLE event_schema_versions
    ALTER COLUMN compatibility_mode SET DEFAULT 'BACKWARD',
    ALTER COLUMN compatibility_mode SET NOT NULL;

ALTER TABLE audit_logs DROP CONSTRAINT IF EXISTS audit_logs_action_check;
DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = to_regclass('event_schema_versions')
          AND conname = 'ck_event_schema_versions_compatibility_mode'
          AND convalidated
          AND pg_get_constraintdef(oid) LIKE '%BACKWARD%'
          AND pg_get_constraintdef(oid) LIKE '%FORWARD%'
          AND pg_get_constraintdef(oid) LIKE '%FULL%'
          AND pg_get_constraintdef(oid) LIKE '%NONE%'
    ) THEN
        ALTER TABLE event_schema_versions
            DROP CONSTRAINT IF EXISTS ck_event_schema_versions_compatibility_mode;
        ALTER TABLE event_schema_versions
            ADD CONSTRAINT ck_event_schema_versions_compatibility_mode
            CHECK (compatibility_mode IN ('BACKWARD', 'FORWARD', 'FULL', 'NONE'));
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = to_regclass('audit_logs')
          AND conname = 'ck_audit_logs_action'
          AND convalidated
          AND pg_get_constraintdef(oid) LIKE '%event.replayed%'
          AND pg_get_constraintdef(oid) LIKE '%destination.created%'
          AND pg_get_constraintdef(oid) LIKE '%destination.updated%'
          AND pg_get_constraintdef(oid) LIKE '%destination.deleted%'
          AND pg_get_constraintdef(oid) LIKE '%secret.rotated%'
          AND pg_get_constraintdef(oid) LIKE '%api_key.revoked%'
          AND pg_get_constraintdef(oid) LIKE '%schema.version_created%'
          AND pg_get_constraintdef(oid) LIKE '%schema.version_activated%'
    ) THEN
        ALTER TABLE audit_logs
            DROP CONSTRAINT IF EXISTS ck_audit_logs_action;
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
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = to_regclass('audit_logs')
          AND conname = 'ck_audit_logs_metadata'
          AND convalidated
          AND pg_get_constraintdef(oid) LIKE '%event.replayed%'
          AND pg_get_constraintdef(oid) LIKE '%schema.version_created%'
          AND pg_get_constraintdef(oid) LIKE '%schema.version_activated%'
          AND pg_get_constraintdef(oid) LIKE '%schema_id%'
          AND pg_get_constraintdef(oid) LIKE '%version%'
    ) THEN
        ALTER TABLE audit_logs
            DROP CONSTRAINT IF EXISTS ck_audit_logs_metadata;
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
    END IF;
END;
$migration$;
