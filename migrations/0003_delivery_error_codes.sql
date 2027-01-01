-- Add bounded, nullable classifications while preserving legacy error strings.
ALTER TABLE events ADD COLUMN IF NOT EXISTS error_code varchar(32);
ALTER TABLE delivery_attempts ADD COLUMN IF NOT EXISTS error_code varchar(32);
