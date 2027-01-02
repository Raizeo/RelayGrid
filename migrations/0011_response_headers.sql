-- Allowlisted, bounded response headers. Existing attempts keep NULL.
ALTER TABLE delivery_attempts ADD COLUMN IF NOT EXISTS response_headers jsonb;
