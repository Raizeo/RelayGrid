CREATE TABLE IF NOT EXISTS event_schema_bindings (
    event_type varchar(255) PRIMARY KEY,
    schema_id varchar(255) NOT NULL,
    enforcement_mode varchar(20) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_event_schema_bindings_mode CHECK (enforcement_mode = 'enforced' OR enforcement_mode = 'audit_only')
);
CREATE TABLE IF NOT EXISTS event_schema_deprecations (
    schema_id varchar(255) NOT NULL,
    version integer NOT NULL,
    deprecated_at timestamptz NOT NULL DEFAULT now(),
    sunset_at timestamptz,
    replacement_version integer,
    PRIMARY KEY (schema_id, version),
    FOREIGN KEY (schema_id, version) REFERENCES event_schema_versions (schema_id, version),
    FOREIGN KEY (schema_id, replacement_version) REFERENCES event_schema_versions (schema_id, version),
    CONSTRAINT ck_event_schema_deprecations_replacement CHECK (replacement_version <> version)
);
-- True when the producer named no schema and a binding supplied it. A retry of that request names none either.
ALTER TABLE events ADD COLUMN IF NOT EXISTS schema_from_binding boolean NOT NULL DEFAULT false;
