-- One row per retry that was let through, kept while it counts against the budget.
CREATE TABLE IF NOT EXISTS retry_reservations (
    id uuid PRIMARY KEY,
    destination varchar(64) NOT NULL,
    reserved_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_retry_reservations_destination_reserved_at
    ON retry_reservations (destination, reserved_at);
