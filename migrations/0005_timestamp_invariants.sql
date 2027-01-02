-- Forward-only migration enforcing state-dependent timestamp invariants on events and delivery_attempts.
-- Pre-checks existing records and aborts with an actionable error if any inconsistent rows exist.

DO $$
DECLARE
    bad_events_count integer;
    bad_events_samples text;
    bad_attempts_count integer;
    bad_attempts_samples text;
BEGIN
    WITH invalid_events AS (
        SELECT
            id::text || ' (status=' || status || ')' AS sample_row,
            created_at,
            id
        FROM events
        WHERE NOT (
            (
                status = 'pending'
                AND processing_started_at IS NULL
                AND next_attempt_at IS NULL
                AND delivered_at IS NULL
            )
            OR (
                status = 'processing'
                AND processing_started_at IS NOT NULL
                AND next_attempt_at IS NULL
                AND delivered_at IS NULL
            )
            OR (
                status = 'retry_scheduled'
                AND processing_started_at IS NULL
                AND next_attempt_at IS NOT NULL
                AND delivered_at IS NULL
            )
            OR (
                status = 'delivered'
                AND processing_started_at IS NULL
                AND next_attempt_at IS NULL
                AND delivered_at IS NOT NULL
            )
            OR (
                status = 'failed'
                AND processing_started_at IS NULL
                AND next_attempt_at IS NULL
                AND delivered_at IS NULL
            )
        )
    )
    SELECT
        (SELECT count(*) FROM invalid_events),
        (SELECT string_agg(sample_row, ', ') FROM (SELECT sample_row FROM invalid_events ORDER BY created_at, id LIMIT 5) s)
    INTO bad_events_count, bad_events_samples;

    WITH invalid_attempts AS (
        SELECT
            id::text || ' (event_id=' || event_id::text || ', status=' || status || ')' AS sample_row,
            started_at,
            id
        FROM delivery_attempts
        WHERE NOT (
            (
                status = 'processing'
                AND completed_at IS NULL
                AND next_retry_at IS NULL
            )
            OR (
                status = 'retry_scheduled'
                AND completed_at IS NOT NULL
                AND completed_at >= started_at
                AND next_retry_at IS NOT NULL
                AND next_retry_at >= completed_at
            )
            OR (
                status IN ('delivered', 'failed', 'interrupted')
                AND completed_at IS NOT NULL
                AND completed_at >= started_at
                AND next_retry_at IS NULL
            )
        )
    )
    SELECT
        (SELECT count(*) FROM invalid_attempts),
        (SELECT string_agg(sample_row, ', ') FROM (SELECT sample_row FROM invalid_attempts ORDER BY started_at, id LIMIT 5) s)
    INTO bad_attempts_count, bad_attempts_samples;

    IF bad_events_count > 0 OR bad_attempts_count > 0 THEN
        RAISE EXCEPTION USING
            ERRCODE = 'check_violation',
            MESSAGE = format(
                'Migration 0005_timestamp_invariants.sql aborted: found %s invalid events row(s) [samples: %s] and %s invalid delivery_attempts row(s) [samples: %s].',
                bad_events_count,
                coalesce(bad_events_samples, 'none'),
                bad_attempts_count,
                coalesce(bad_attempts_samples, 'none')
            ),
            HINT = 'Inspect and repair or remove rows whose timestamps violate state invariants before re-running migrations.';
    END IF;
END
$$;

ALTER TABLE events
    ADD CONSTRAINT ck_events_timestamp_invariants CHECK (
        (
            status IN ('pending', 'routed')
            AND processing_started_at IS NULL
            AND next_attempt_at IS NULL
            AND delivered_at IS NULL
        )
        OR (
            status = 'processing'
            AND processing_started_at IS NOT NULL
            AND next_attempt_at IS NULL
            AND delivered_at IS NULL
        )
        OR (
            status = 'retry_scheduled'
            AND processing_started_at IS NULL
            AND next_attempt_at IS NOT NULL
            AND delivered_at IS NULL
        )
        OR (
            status = 'delivered'
            AND processing_started_at IS NULL
            AND next_attempt_at IS NULL
            AND delivered_at IS NOT NULL
        )
        OR (
            status = 'failed'
            AND processing_started_at IS NULL
            AND next_attempt_at IS NULL
            AND delivered_at IS NULL
        )
    );

ALTER TABLE delivery_attempts
    ADD CONSTRAINT ck_delivery_attempts_timestamp_invariants CHECK (
        (
            status = 'processing'
            AND completed_at IS NULL
            AND next_retry_at IS NULL
        )
        OR (
            status = 'retry_scheduled'
            AND completed_at IS NOT NULL
            AND completed_at >= started_at
            AND next_retry_at IS NOT NULL
            AND next_retry_at >= completed_at
        )
        OR (
            (status = 'delivered' OR status = 'failed' OR status = 'interrupted')
            AND completed_at IS NOT NULL
            AND completed_at >= started_at
            AND next_retry_at IS NULL
        )
    );
