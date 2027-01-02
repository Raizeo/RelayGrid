CREATE TABLE IF NOT EXISTS tenants (
    id uuid PRIMARY KEY,
    name varchar(128) NOT NULL UNIQUE,
    legal_hold boolean NOT NULL DEFAULT false,
    retention_days integer NOT NULL DEFAULT 30 CHECK (retention_days BETWEEN 1 AND 3650),
    created_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO tenants (id, name)
VALUES ('00000000-0000-0000-0000-000000000001', 'legacy')
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS api_credentials (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    key_hash varchar(128) NOT NULL UNIQUE,
    key_prefix varchar(16) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);
CREATE INDEX IF NOT EXISTS ix_api_credentials_tenant_id ON api_credentials (tenant_id);

ALTER TABLE events ADD COLUMN IF NOT EXISTS tenant_id uuid;
UPDATE events SET tenant_id = '00000000-0000-0000-0000-000000000001' WHERE tenant_id IS NULL;
ALTER TABLE events ALTER COLUMN tenant_id SET DEFAULT '00000000-0000-0000-0000-000000000001';
ALTER TABLE events ALTER COLUMN tenant_id SET NOT NULL;
ALTER TABLE events DROP CONSTRAINT IF EXISTS fk_events_tenant_id;
ALTER TABLE events ADD CONSTRAINT fk_events_tenant_id FOREIGN KEY (tenant_id) REFERENCES tenants(id) ON DELETE RESTRICT;
DROP INDEX IF EXISTS ix_events_idempotency_key;
ALTER TABLE events DROP CONSTRAINT IF EXISTS events_idempotency_key_key;
CREATE UNIQUE INDEX IF NOT EXISTS ix_events_tenant_idempotency_key
    ON events (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_events_tenant_created_id ON events (tenant_id, created_at DESC, id DESC);

ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS tenant_id uuid;
UPDATE audit_logs SET tenant_id = '00000000-0000-0000-0000-000000000001' WHERE tenant_id IS NULL;
ALTER TABLE audit_logs ALTER COLUMN tenant_id SET DEFAULT '00000000-0000-0000-0000-000000000001';
ALTER TABLE audit_logs ALTER COLUMN tenant_id SET NOT NULL;
ALTER TABLE audit_logs DROP CONSTRAINT IF EXISTS fk_audit_logs_tenant_id;
ALTER TABLE audit_logs ADD CONSTRAINT fk_audit_logs_tenant_id FOREIGN KEY (tenant_id) REFERENCES tenants(id) ON DELETE RESTRICT;
ALTER TABLE audit_logs DROP CONSTRAINT IF EXISTS audit_logs_action_check;
ALTER TABLE audit_logs DROP CONSTRAINT IF EXISTS ck_audit_logs_action;
ALTER TABLE audit_logs ADD CONSTRAINT ck_audit_logs_action CHECK (
    action IN (
        'event.replayed', 'destination.created', 'destination.updated', 'destination.deleted',
        'secret.rotated', 'api_key.revoked', 'data.export.requested', 'data.export.completed',
        'data.export.failed', 'data.delete.requested', 'data.delete.completed', 'data.delete.failed'
    )
);
ALTER TABLE audit_logs DROP CONSTRAINT IF EXISTS ck_audit_logs_metadata;
ALTER TABLE audit_logs ADD CONSTRAINT ck_audit_logs_metadata CHECK (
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
            action IN ('data.export.completed', 'data.delete.completed')
            AND metadata - ARRAY['event_count', 'attempt_count'] = '{}'::jsonb
        )
        OR (
            action IN ('data.export.failed', 'data.delete.failed')
            AND metadata - ARRAY['failure_code'] = '{}'::jsonb
        )
        OR (
            action NOT IN (
                'event.replayed',
                'data.export.completed',
                'data.delete.completed',
                'data.export.failed',
                'data.delete.failed'
            )
            AND metadata = '{}'::jsonb
        )
    )
);
CREATE INDEX IF NOT EXISTS ix_audit_logs_tenant_occurred_id ON audit_logs (tenant_id, occurred_at DESC, id);

CREATE TABLE IF NOT EXISTS data_jobs (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    kind varchar(16) NOT NULL CHECK (kind IN ('export', 'delete')),
    status varchar(16) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'processing', 'completed', 'failed', 'expired')),
    cursor_event_id uuid,
    page_number integer NOT NULL DEFAULT 0,
    scope_before timestamptz NOT NULL DEFAULT now(),
    lease_until timestamptz,
    attempts integer NOT NULL DEFAULT 0,
    resources_processed jsonb NOT NULL DEFAULT '{}'::jsonb,
    artifact_path text,
    artifact_sha256 varchar(64),
    artifact_bytes bigint,
    expires_at timestamptz,
    failure_code varchar(64),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_data_jobs_tenant_created ON data_jobs (tenant_id, created_at DESC, id);
CREATE INDEX IF NOT EXISTS ix_data_jobs_claim ON data_jobs (status, lease_until, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_data_jobs_one_active_per_tenant
    ON data_jobs (tenant_id) WHERE status IN ('pending', 'processing');
