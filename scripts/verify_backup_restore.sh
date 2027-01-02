#!/usr/bin/env bash
set -euo pipefail

# Exercise pg_dump/pg_restore against disposable source and empty target databases.
# The source schema is migrated and receives temporary, uniquely tagged smoke rows.
# Those rows are removed from the source on exit; the restored target is left intact.

set +x

DATABASE_URL="${DATABASE_URL:-}"
RESTORE_DATABASE_URL="${RESTORE_DATABASE_URL:-}"
SEED_EVENTS="${BACKUP_RESTORE_SEED_EVENTS:-true}"
API_PORT="${API_PORT:-8123}"

if [[ -z "$DATABASE_URL" || -z "$RESTORE_DATABASE_URL" ]]; then
  echo "ERROR: DATABASE_URL and RESTORE_DATABASE_URL must point to separate PostgreSQL databases." >&2
  exit 2
fi
if [[ "$DATABASE_URL" == "$RESTORE_DATABASE_URL" ]]; then
  echo "ERROR: source and restore database URLs must be different." >&2
  exit 2
fi
case "$SEED_EVENTS" in
  true|false) ;;
  *) echo "ERROR: BACKUP_RESTORE_SEED_EVENTS must be true or false." >&2; exit 2 ;;
esac
if ! [[ "$API_PORT" =~ ^[0-9]+$ ]] || (( API_PORT < 1 || API_PORT > 65535 )); then
  echo "ERROR: API_PORT must be a valid TCP port." >&2
  exit 2
fi

for command in pg_dump pg_restore psql python curl; do
  if ! command -v "$command" >/dev/null 2>&1; then
    echo "ERROR: required command is not installed: $command" >&2
    exit 2
  fi
done

work_dir="$(mktemp -d "${TMPDIR:-/tmp}/arealis-backup-restore.XXXXXX")"
run_id="$(python -c 'import uuid; print(uuid.uuid4())')"
seeded=0
api_pid=""

cleanup() {
  local exit_code=$?
  if [[ -n "$api_pid" ]]; then
    kill "$api_pid" >/dev/null 2>&1 || true
    wait "$api_pid" >/dev/null 2>&1 || true
  fi
  if (( seeded )); then
    psql -X -q -v ON_ERROR_STOP=1 \
      -c "DELETE FROM events WHERE payload ->> 'smoke_run' = '$run_id'" "$DATABASE_URL" \
      >/dev/null 2>&1 || true
  fi
  rm -rf "$work_dir"
  exit "$exit_code"
}
trap cleanup EXIT

query() {
  psql -X -q -t -A -v ON_ERROR_STOP=1 -c "$2" "$1"
}

echo "Applying current migrations to the source database."
DATABASE_URL="$DATABASE_URL" python -m app.db.migrate

target_objects="$(query "$RESTORE_DATABASE_URL" "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%' AND c.relkind IN ('r', 'p', 'v', 'm', 'S') AND c.relname NOT LIKE 'pg_%'")"
if [[ "$target_objects" != "0" ]]; then
  echo "ERROR: restore target is not empty; no objects were removed." >&2
  exit 1
fi

if [[ "$SEED_EVENTS" == true ]]; then
  # Mark first so the exit trap also removes rows if insertion or a later check fails.
  seeded=1
  psql -X -q -v ON_ERROR_STOP=1 -v run_id="$run_id" "$DATABASE_URL" <<'SQL'
INSERT INTO events (
    id, event_type, payload, status, attempts, next_attempt_at, last_error,
    delivered_at, idempotency_key, request_id, processing_started_at, traceparent
) VALUES
    (gen_random_uuid(), 'relaygrid.backup_restore_smoke', jsonb_build_object('smoke_run', :'run_id', 'ordinal', 1), 'pending', 0, NULL, NULL, NULL, 'backup-smoke-' || :'run_id' || '-1', 'backup-smoke-' || :'run_id' || '-1', NULL, NULL),
    (gen_random_uuid(), 'relaygrid.backup_restore_smoke', jsonb_build_object('smoke_run', :'run_id', 'ordinal', 2), 'processing', 1, NULL, NULL, NULL, 'backup-smoke-' || :'run_id' || '-2', 'backup-smoke-' || :'run_id' || '-2', now(), NULL),
    (gen_random_uuid(), 'relaygrid.backup_restore_smoke', jsonb_build_object('smoke_run', :'run_id', 'ordinal', 3), 'retry_scheduled', 2, now() + interval '1 minute', 'temporary smoke failure', NULL, 'backup-smoke-' || :'run_id' || '-3', 'backup-smoke-' || :'run_id' || '-3', NULL, NULL),
    (gen_random_uuid(), 'relaygrid.backup_restore_smoke', jsonb_build_object('smoke_run', :'run_id', 'ordinal', 4), 'delivered', 1, NULL, NULL, now(), 'backup-smoke-' || :'run_id' || '-4', 'backup-smoke-' || :'run_id' || '-4', NULL, NULL),
    (gen_random_uuid(), 'relaygrid.backup_restore_smoke', jsonb_build_object('smoke_run', :'run_id', 'ordinal', 5), 'failed', 5, NULL, 'permanent smoke failure', NULL, 'backup-smoke-' || :'run_id' || '-5', 'backup-smoke-' || :'run_id' || '-5', NULL, NULL);

INSERT INTO delivery_attempts (
    id, event_id, attempt_number, status, started_at, completed_at,
    response_status, error, duration_ms, next_retry_at
)
SELECT gen_random_uuid(), event.id, 1, attempt.status, now(), attempt.completed_at,
       attempt.response_status, attempt.error, attempt.duration_ms, attempt.next_retry_at
FROM (VALUES
    (2, 'processing', NULL::timestamptz, NULL::integer, NULL::text, NULL::integer, NULL::timestamptz),
    (3, 'retry_scheduled', now(), 503, 'temporary smoke failure', 17, now() + interval '1 minute'),
    (4, 'delivered', now(), 204, NULL::text, 12, NULL::timestamptz),
    (5, 'failed', now(), 400, 'permanent smoke failure', 9, NULL::timestamptz)
) AS attempt(ordinal, status, completed_at, response_status, error, duration_ms, next_retry_at)
JOIN events AS event
  ON event.payload ->> 'smoke_run' = :'run_id'
 AND event.payload ->> 'ordinal' = attempt.ordinal::text;
SQL
fi

expected_events="$(query "$DATABASE_URL" 'SELECT count(*) FROM events')"
expected_attempts="$(query "$DATABASE_URL" 'SELECT count(*) FROM delivery_attempts')"
expected_migrations="$(query "$DATABASE_URL" 'SELECT count(*) FROM schema_migrations')"
if [[ "$SEED_EVENTS" == false && "$expected_events" != "0" ]]; then
  echo "ERROR: empty-data verification requires a source database with no events." >&2
  exit 1
fi

if [[ "$SEED_EVENTS" == true ]]; then
  smoke_events="$(query "$DATABASE_URL" "SELECT count(*) FROM events WHERE payload ->> 'smoke_run' = '$run_id'")"
  smoke_attempts="$(query "$DATABASE_URL" "SELECT count(*) FROM delivery_attempts AS attempt JOIN events AS event ON event.id = attempt.event_id WHERE event.payload ->> 'smoke_run' = '$run_id'")"
  if [[ "$smoke_events" != "5" || "$smoke_attempts" != "4" ]]; then
    echo "ERROR: failed to seed expected smoke rows (events: $smoke_events, attempts: $smoke_attempts)." >&2
    exit 1
  fi
  query "$DATABASE_URL" "SELECT to_jsonb(event)::text FROM events AS event WHERE event.payload ->> 'smoke_run' = '$run_id' ORDER BY event.id" >"$work_dir/source-events.txt"
  query "$DATABASE_URL" "SELECT to_jsonb(attempt)::text FROM delivery_attempts AS attempt JOIN events AS event ON event.id = attempt.event_id WHERE event.payload ->> 'smoke_run' = '$run_id' ORDER BY attempt.id" >"$work_dir/source-attempts.txt"
fi

echo "Creating custom-format PostgreSQL backup."
pg_dump --format=custom --no-owner --no-privileges --file="$work_dir/backup.dump" "$DATABASE_URL"

echo "Restoring into the empty target database."
pg_restore --exit-on-error --no-owner --no-privileges --dbname="$RESTORE_DATABASE_URL" "$work_dir/backup.dump"

echo "Applying migrations to the restored database."
DATABASE_URL="$RESTORE_DATABASE_URL" python -m app.db.migrate

restored_events="$(query "$RESTORE_DATABASE_URL" 'SELECT count(*) FROM events')"
restored_attempts="$(query "$RESTORE_DATABASE_URL" 'SELECT count(*) FROM delivery_attempts')"
restored_migrations="$(query "$RESTORE_DATABASE_URL" 'SELECT count(*) FROM schema_migrations')"
if [[ "$restored_events" != "$expected_events" || "$restored_attempts" != "$expected_attempts" || "$restored_migrations" != "$expected_migrations" ]]; then
  echo "ERROR: row counts differ after restore (events $expected_events/$restored_events, attempts $expected_attempts/$restored_attempts, migrations $expected_migrations/$restored_migrations)." >&2
  exit 1
fi

if [[ "$SEED_EVENTS" == true ]]; then
  query "$RESTORE_DATABASE_URL" "SELECT to_jsonb(event)::text FROM events AS event WHERE event.payload ->> 'smoke_run' = '$run_id' ORDER BY event.id" >"$work_dir/restored-events.txt"
  query "$RESTORE_DATABASE_URL" "SELECT to_jsonb(attempt)::text FROM delivery_attempts AS attempt JOIN events AS event ON event.id = attempt.event_id WHERE event.payload ->> 'smoke_run' = '$run_id' ORDER BY attempt.id" >"$work_dir/restored-attempts.txt"
  if ! cmp -s "$work_dir/source-events.txt" "$work_dir/restored-events.txt"; then
    echo "ERROR: event IDs, payloads, statuses, or idempotency keys changed during restore." >&2
    exit 1
  fi
  if ! cmp -s "$work_dir/source-attempts.txt" "$work_dir/restored-attempts.txt"; then
    echo "ERROR: delivery attempt records changed during restore." >&2
    exit 1
  fi
fi

pg_dump --schema-only --no-owner --no-privileges --no-comments "$DATABASE_URL" >"$work_dir/source-schema.sql"
pg_dump --schema-only --no-owner --no-privileges --no-comments "$RESTORE_DATABASE_URL" >"$work_dir/restored-schema.sql"
python - "$work_dir/source-schema.sql" "$work_dir/restored-schema.sql" <<'PY'
import sys
from pathlib import Path


def normalized_dump(path: str) -> str:
    import re

    def _canon_array_cast(match: re.Match[str]) -> str:
        items = [
            f"({item.strip()})::text" if not item.strip().endswith("::text") else item.strip()
            for item in match.group(1).split(",")
        ]
        return f"ARRAY[{', '.join(items)}]"

    lines = Path(path).read_text(encoding="utf-8").splitlines()
    normalized = []
    for line in lines:
        if line.startswith(("\\restrict ", "\\unrestrict ")):
            continue
        # pg_restore deparses (ARRAY['a'::character varying, ...])::text[] as
        # ARRAY[('a'::character varying)::text, ...].
        line = re.sub(r"\(ARRAY\[([^\]]+)\]\)::text\[\]", _canon_array_cast, line)
        normalized.append(line)
    return "\n".join(normalized)


if normalized_dump(sys.argv[1]) != normalized_dump(sys.argv[2]):
    import difflib
    diff = difflib.unified_diff(
        normalized_dump(sys.argv[1]).splitlines(),
        normalized_dump(sys.argv[2]).splitlines(),
        fromfile="source-schema.sql",
        tofile="restored-schema.sql",
        lineterm="",
    )
    print("\n".join(diff), file=sys.stderr)
    raise SystemExit("ERROR: source and restored PostgreSQL schemas differ.")
PY

api_url="http://127.0.0.1:$API_PORT"
DATABASE_URL="$RESTORE_DATABASE_URL" \
RELAYGRID_AUTH_DISABLED=true \
RELAYGRID_API_KEY= \
ENABLE_TEST_WEBHOOK=false \
python -m uvicorn app.receiver.main:app --host 127.0.0.1 --port "$API_PORT" --log-level warning \
  >"$work_dir/api.log" 2>&1 &
api_pid=$!

ready=0
for _ in $(seq 1 30); do
  if curl --fail --silent --show-error --max-time 2 "$api_url/ready" >/dev/null 2>&1; then
    ready=1
    break
  fi
  if ! kill -0 "$api_pid" >/dev/null 2>&1; then
    echo "ERROR: API exited before /ready succeeded." >&2
    exit 1
  fi
  sleep 1
done
if (( ! ready )); then
  echo "ERROR: restored API did not become ready." >&2
  exit 1
fi

curl --fail --silent --show-error --max-time 5 \
  "$api_url/v1/events?event_type=relaygrid.backup_restore_smoke&limit=10" \
  >"$work_dir/events.json"
python - "$work_dir/events.json" "$([[ "$SEED_EVENTS" == true ]] && echo 5 || echo 0)" <<'PY'
import json
import sys
from pathlib import Path

page = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
expected = int(sys.argv[2])
if page.get("total") != expected or len(page.get("items", [])) != expected:
    raise SystemExit("ERROR: GET /v1/events returned an unexpected smoke-event count.")
PY

echo "Backup/restore smoke test passed (events: $expected_events, delivery attempts: $expected_attempts)."
