CREATE TABLE IF NOT EXISTS event_schema_versions (
    schema_id varchar(255) NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    document jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (schema_id, version)
);
CREATE OR REPLACE RULE event_schema_versions_no_update AS ON UPDATE TO event_schema_versions DO INSTEAD NOTHING;
CREATE OR REPLACE RULE event_schema_versions_no_delete AS ON DELETE TO event_schema_versions DO INSTEAD NOTHING;
CREATE TABLE IF NOT EXISTS event_schema_activations (
    schema_id varchar(255) NOT NULL,
    version integer NOT NULL,
    sequence integer NOT NULL,
    activated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (schema_id, version),
    UNIQUE (schema_id, sequence),
    FOREIGN KEY (schema_id, version) REFERENCES event_schema_versions (schema_id, version)
);
ALTER TABLE events ADD COLUMN IF NOT EXISTS schema_id varchar(255);
ALTER TABLE events ADD COLUMN IF NOT EXISTS schema_version integer;
ALTER TABLE events DROP CONSTRAINT IF EXISTS ck_events_schema_pair;
ALTER TABLE events ADD CONSTRAINT ck_events_schema_pair CHECK ((schema_id IS NULL) = (schema_version IS NULL));
ALTER TABLE events DROP CONSTRAINT IF EXISTS fk_events_schema_version;
ALTER TABLE events ADD CONSTRAINT fk_events_schema_version FOREIGN KEY (schema_id, schema_version) REFERENCES event_schema_versions (schema_id, version);
