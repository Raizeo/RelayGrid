ALTER TABLE events ADD COLUMN IF NOT EXISTS destination_ids jsonb;

ALTER TABLE events ADD COLUMN IF NOT EXISTS lease_generation integer NOT NULL DEFAULT 0;

ALTER TABLE delivery_attempts ADD COLUMN IF NOT EXISTS lease_generation integer NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS destinations (
	id UUID NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	url TEXT NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS ordering_groups (
	destination_id UUID NOT NULL, 
	ordering_key VARCHAR(255) NOT NULL, 
	last_position BIGINT NOT NULL, 
	PRIMARY KEY (destination_id, ordering_key), 
	FOREIGN KEY(destination_id) REFERENCES destinations (id)
);

CREATE TABLE IF NOT EXISTS destination_deliveries (
	id UUID NOT NULL, 
	event_id UUID NOT NULL, 
	destination_id UUID NOT NULL, 
	target_url TEXT NOT NULL, 
	ordering_key VARCHAR(255), 
	ordering_position BIGINT, 
	ordering_released_at TIMESTAMP WITH TIME ZONE, 
	status VARCHAR(30) NOT NULL, 
	attempts INTEGER NOT NULL, 
	lease_generation INTEGER DEFAULT '0' NOT NULL, 
	next_attempt_at TIMESTAMP WITH TIME ZONE, 
	processing_started_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	delivered_at TIMESTAMP WITH TIME ZONE, 
	last_error TEXT, 
	error_code VARCHAR(32), 
	PRIMARY KEY (id), 
	UNIQUE (event_id, destination_id), 
	UNIQUE (destination_id, ordering_key, ordering_position), 
	CONSTRAINT ck_delivery_order_pair CHECK ((ordering_key IS NULL) = (ordering_position IS NULL)), 
	CONSTRAINT ck_delivery_order_positive CHECK (ordering_position IS NULL OR ordering_position > 0), 
	FOREIGN KEY(event_id) REFERENCES events (id) ON DELETE CASCADE, 
	FOREIGN KEY(destination_id) REFERENCES destinations (id)
);

CREATE INDEX IF NOT EXISTS ix_destination_delivery_due ON destination_deliveries (status, next_attempt_at, created_at);

CREATE INDEX IF NOT EXISTS ix_destination_delivery_order ON destination_deliveries (destination_id, ordering_key, ordering_position) WHERE status <> 'delivered' AND ordering_released_at IS NULL AND ordering_key IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_destination_active_group ON destination_deliveries (destination_id, ordering_key) WHERE status = 'processing' AND ordering_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS destination_attempts (
	id UUID NOT NULL, 
	delivery_id UUID NOT NULL, 
	attempt_number INTEGER NOT NULL, 
	lease_generation INTEGER DEFAULT '0' NOT NULL, 
	status VARCHAR(30) NOT NULL, 
	started_at TIMESTAMP WITH TIME ZONE NOT NULL, 
	completed_at TIMESTAMP WITH TIME ZONE, 
	response_status INTEGER, 
	error TEXT, 
	error_code VARCHAR(32), 
	duration_ms INTEGER, 
	next_retry_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (id), 
	UNIQUE (delivery_id, attempt_number), 
	FOREIGN KEY(delivery_id) REFERENCES destination_deliveries (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_destination_attempts_delivery_id ON destination_attempts (delivery_id);
