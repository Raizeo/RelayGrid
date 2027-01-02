-- Hash-chained tamper evidence and strict append-only triggers for audit_logs.
-- Legacy rows created under 0004_security_audit_log.sql are backfilled in
-- deterministic (occurred_at, id) order before NOT NULL and trigger enforcement.

DROP RULE IF EXISTS audit_logs_no_update ON audit_logs;
DROP RULE IF EXISTS audit_logs_no_delete ON audit_logs;

ALTER TABLE audit_logs
    ADD COLUMN IF NOT EXISTS seq bigint,
    ADD COLUMN IF NOT EXISTS prev_hash char(64),
    ADD COLUMN IF NOT EXISTS entry_hash char(64);

DO $$
DECLARE
    r record;
    next_seq bigint := 0;
    prev_h char(64) := repeat('0', 64);
    metadata_json text;
    canonical text;
    computed_hash char(64);
BEGIN
    -- Prevent concurrent writers during migration backfill.
    PERFORM pg_advisory_xact_lock(
        hashtext('relaygrid.audit_logs.chain:' || current_schema())
    );

    FOR r IN
        SELECT
            id,
            occurred_at,
            action,
            resource_type,
            resource_id,
            actor_id,
            request_id,
            metadata
        FROM audit_logs
        ORDER BY occurred_at ASC, id ASC
    LOOP
        next_seq := next_seq + 1;

        SELECT '{' || COALESCE(
            string_agg(
                COALESCE(to_json(kv.key)::text, 'null')
                || ':'
                || COALESCE(to_json(kv.value)::text, 'null'),
                ',' ORDER BY kv.key COLLATE "C"
            ),
            ''
        ) || '}'
        INTO metadata_json
        FROM jsonb_each_text(r.metadata) AS kv(key, value);

        canonical := '{'
            || '"action":' || COALESCE(to_json(r.action)::text, 'null')
            || ',"actor_id":' || COALESCE(to_json(r.actor_id)::text, 'null')
            || ',"id":' || COALESCE(to_json(r.id::text)::text, 'null')
            || ',"metadata":' || metadata_json
            || ',"occurred_at":' || COALESCE(
                to_json(
                    to_char(
                        r.occurred_at AT TIME ZONE 'UTC',
                        'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'
                    )
                )::text,
                'null'
            )
            || ',"prev_hash":' || COALESCE(to_json(prev_h)::text, 'null')
            || ',"request_id":' || COALESCE(to_json(r.request_id)::text, 'null')
            || ',"resource_id":' || COALESCE(to_json(r.resource_id)::text, 'null')
            || ',"resource_type":' || COALESCE(to_json(r.resource_type)::text, 'null')
            || ',"seq":' || next_seq::text
            || '}';

        computed_hash := encode(sha256(convert_to(canonical, 'UTF8')), 'hex');

        UPDATE audit_logs
        SET
            seq = next_seq,
            prev_hash = prev_h,
            entry_hash = computed_hash
        WHERE id = r.id;

        prev_h := computed_hash;
    END LOOP;
END $$;

ALTER TABLE audit_logs
    ALTER COLUMN seq SET NOT NULL,
    ALTER COLUMN prev_hash SET NOT NULL,
    ALTER COLUMN entry_hash SET NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_audit_logs_seq ON audit_logs (seq);

ALTER TABLE audit_logs
    ADD CONSTRAINT ck_audit_logs_seq_positive CHECK (seq > 0),
    ADD CONSTRAINT ck_audit_logs_prev_hash CHECK (prev_hash ~ '^[0-9a-f]{64}$'),
    ADD CONSTRAINT ck_audit_logs_entry_hash CHECK (entry_hash ~ '^[0-9a-f]{64}$');

CREATE OR REPLACE FUNCTION audit_logs_reject_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs is append-only'
        USING ERRCODE = 'integrity_constraint_violation';
END;
$$;

DROP TRIGGER IF EXISTS audit_logs_no_update_delete ON audit_logs;
CREATE TRIGGER audit_logs_no_update_delete
    BEFORE UPDATE OR DELETE ON audit_logs
    FOR EACH ROW
    EXECUTE FUNCTION audit_logs_reject_mutation();

DROP TRIGGER IF EXISTS audit_logs_no_truncate ON audit_logs;
CREATE TRIGGER audit_logs_no_truncate
    BEFORE TRUNCATE ON audit_logs
    FOR EACH STATEMENT
    EXECUTE FUNCTION audit_logs_reject_mutation();
