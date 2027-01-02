-- One row per cluster-wide role. Its owner does the work until expires_at, by the database clock.
CREATE TABLE IF NOT EXISTS worker_leases (
    name VARCHAR(64) PRIMARY KEY,
    owner_id UUID NOT NULL,
    acquired_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    fencing_token BIGINT NOT NULL DEFAULT 1
);
