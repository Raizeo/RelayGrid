-- Additive external checkpoint metadata table for audit_logs.
-- Stores signed checkpoint metadata only (never private key material)
-- and enforces append-only immutability via PostgreSQL triggers.

CREATE TABLE IF NOT EXISTS audit_checkpoints (
    checkpoint_id uuid PRIMARY KEY,
    seq_start bigint NOT NULL CHECK (seq_start > 0),
    seq_end bigint NOT NULL CHECK (seq_end >= seq_start),
    row_count bigint NOT NULL CHECK (row_count = seq_end - seq_start + 1),
    head_hash char(64) NOT NULL CHECK (head_hash ~ '^[0-9a-f]{64}$'),
    prev_checkpoint_hash char(64) CHECK (
        prev_checkpoint_hash IS NULL OR prev_checkpoint_hash ~ '^[0-9a-f]{64}$'
    ),
    manifest_hash char(64) NOT NULL UNIQUE CHECK (manifest_hash ~ '^[0-9a-f]{64}$'),
    key_id char(64) NOT NULL CHECK (key_id ~ '^[0-9a-f]{64}$'),
    signature text NOT NULL CHECK (length(signature) > 0),
    created_at timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_audit_checkpoints_seq_range UNIQUE (seq_start, seq_end)
);

CREATE INDEX IF NOT EXISTS ix_audit_checkpoints_seq_end
    ON audit_checkpoints (seq_end DESC);

CREATE OR REPLACE FUNCTION audit_checkpoints_reject_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'audit_checkpoints is append-only'
        USING ERRCODE = 'integrity_constraint_violation';
END;
$$;

DROP TRIGGER IF EXISTS audit_checkpoints_no_update_delete ON audit_checkpoints;
CREATE TRIGGER audit_checkpoints_no_update_delete
    BEFORE UPDATE OR DELETE ON audit_checkpoints
    FOR EACH ROW
    EXECUTE FUNCTION audit_checkpoints_reject_mutation();

DROP TRIGGER IF EXISTS audit_checkpoints_no_truncate ON audit_checkpoints;
CREATE TRIGGER audit_checkpoints_no_truncate
    BEFORE TRUNCATE ON audit_checkpoints
    FOR EACH STATEMENT
    EXECUTE FUNCTION audit_checkpoints_reject_mutation();
