ALTER TABLE destinations ADD COLUMN IF NOT EXISTS active_revision_id uuid;
ALTER TABLE destination_deliveries ADD COLUMN IF NOT EXISTS destination_revision_id uuid;
ALTER TABLE destination_deliveries ADD COLUMN IF NOT EXISTS headers_snapshot jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE destination_deliveries ADD COLUMN IF NOT EXISTS max_attempts_snapshot integer NOT NULL DEFAULT 5;
ALTER TABLE destination_deliveries ADD COLUMN IF NOT EXISTS retry_backoff_base_snapshot integer NOT NULL DEFAULT 2;
ALTER TABLE destination_deliveries ADD COLUMN IF NOT EXISTS retry_backoff_max_snapshot integer NOT NULL DEFAULT 300;
ALTER TABLE destination_deliveries ADD COLUMN IF NOT EXISTS signing_key_version varchar(128);

CREATE TABLE IF NOT EXISTS destination_revisions (
    id uuid PRIMARY KEY,
    destination_id uuid NOT NULL REFERENCES destinations(id) ON DELETE CASCADE,
    revision integer NOT NULL,
    name varchar(255) NOT NULL,
    url text NOT NULL,
    enabled boolean NOT NULL,
    headers jsonb NOT NULL DEFAULT '{}'::jsonb,
    max_attempts integer NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
    retry_backoff_base_seconds integer NOT NULL DEFAULT 2,
    retry_backoff_max_seconds integer NOT NULL DEFAULT 300,
    signing_key_version varchar(128),
    created_at timestamptz NOT NULL,
    UNIQUE (destination_id, revision)
);
CREATE INDEX IF NOT EXISTS ix_destination_revisions_destination_id ON destination_revisions(destination_id);

INSERT INTO destination_revisions (id, destination_id, revision, name, url, enabled, created_at)
SELECT gen_random_uuid(), id, 1, name, url, enabled, created_at FROM destinations
ON CONFLICT (destination_id, revision) DO NOTHING;
UPDATE destinations d SET active_revision_id = r.id
FROM destination_revisions r WHERE r.destination_id = d.id AND r.revision = 1 AND d.active_revision_id IS NULL;
WITH legacy_urls AS (
    SELECT DISTINCT destination_id, target_url FROM destination_deliveries
), numbered AS (
    SELECT destination_id, target_url,
           row_number() OVER (PARTITION BY destination_id ORDER BY target_url) + 1 AS revision
    FROM legacy_urls u
    WHERE NOT EXISTS (SELECT 1 FROM destinations d WHERE d.id = u.destination_id AND d.url = u.target_url)
)
INSERT INTO destination_revisions (id, destination_id, revision, name, url, enabled, created_at)
SELECT gen_random_uuid(), n.destination_id, n.revision, d.name, n.target_url, d.enabled, now()
FROM numbered n JOIN destinations d ON d.id = n.destination_id
ON CONFLICT (destination_id, revision) DO NOTHING;
UPDATE destination_deliveries dd SET destination_revision_id = r.id
FROM destination_revisions r
WHERE r.destination_id = dd.destination_id AND r.url = dd.target_url AND dd.destination_revision_id IS NULL;

ALTER TABLE destinations DROP CONSTRAINT IF EXISTS fk_destination_active_revision;
ALTER TABLE destinations ADD CONSTRAINT fk_destination_active_revision
    FOREIGN KEY (active_revision_id) REFERENCES destination_revisions(id);
ALTER TABLE destination_deliveries DROP CONSTRAINT IF EXISTS fk_delivery_destination_revision;
ALTER TABLE destination_deliveries ADD CONSTRAINT fk_delivery_destination_revision
    FOREIGN KEY (destination_revision_id) REFERENCES destination_revisions(id);

CREATE OR REPLACE FUNCTION reject_destination_revision_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'destination revisions are immutable';
END;
$$;
DROP TRIGGER IF EXISTS destination_revisions_immutable ON destination_revisions;
CREATE TRIGGER destination_revisions_immutable BEFORE UPDATE OR DELETE ON destination_revisions
FOR EACH ROW EXECUTE FUNCTION reject_destination_revision_mutation();

ALTER TABLE events DROP CONSTRAINT IF EXISTS ck_events_timestamp_invariants;
ALTER TABLE events ADD CONSTRAINT ck_events_timestamp_invariants CHECK (
    (status IN ('pending', 'routed') AND processing_started_at IS NULL AND next_attempt_at IS NULL AND delivered_at IS NULL)
    OR (status = 'processing' AND processing_started_at IS NOT NULL AND next_attempt_at IS NULL AND delivered_at IS NULL)
    OR (status = 'retry_scheduled' AND processing_started_at IS NULL AND next_attempt_at IS NOT NULL AND delivered_at IS NULL)
    OR (status = 'delivered' AND processing_started_at IS NULL AND next_attempt_at IS NULL AND delivered_at IS NOT NULL)
    OR (status = 'failed' AND processing_started_at IS NULL AND next_attempt_at IS NULL AND delivered_at IS NULL)
);
