#!/usr/bin/env bash
# End-to-end smoke test of the production Compose stack (compose.yaml).
#
# Starts PostgreSQL, the API (which runs migrations first), the worker and a
# local delivery destination from an empty volume. Sends one event, checks it
# is delivered and its attempt recorded, then stops and restarts the stack on
# the same volume and checks that the event and its attempts are still there.
#
# Uses only local containers, under a unique Compose project name with
# throwaway secrets, so it never touches a running local stack. The project
# and its volume are removed on success or failure; on failure, service logs
# are printed with the secrets masked.
#
# Usage: scripts/compose_smoke.sh
# Needs: Docker with Compose 2.24.4+, curl, python3.
# Optional: SMOKE_TIMEOUT_SECONDS (default 120) for each wait.
set -euo pipefail

cd "$(dirname "$0")/.."

PROJECT="relaygrid-smoke-$(date +%s)-$$"
TIMEOUT="${SMOKE_TIMEOUT_SECONDS:-120}"

POSTGRES_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
RELAYGRID_API_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
export POSTGRES_PASSWORD RELAYGRID_API_KEY
unset RELAYGRID_API_KEYS
if [[ "${GITHUB_ACTIONS:-}" == "true" ]]; then
  echo "::add-mask::${POSTGRES_PASSWORD}"
  echo "::add-mask::${RELAYGRID_API_KEY}"
fi

compose() {
  docker compose -p "$PROJECT" -f compose.yaml -f scripts/compose_smoke/compose.smoke.yaml "$@"
}

mask() {
  sed -e "s/${POSTGRES_PASSWORD}/[postgres-password]/g" -e "s/${RELAYGRID_API_KEY}/[api-key]/g"
}

step() { printf '\n==> %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

cleanup() {
  local status=$?
  trap - EXIT INT TERM
  if [[ $status -ne 0 ]]; then
    printf '\n==> Smoke test failed (exit %s). Service status and logs:\n' "$status" >&2
    compose ps --all 2>&1 | mask >&2 || true
    compose logs --no-color --timestamps 2>&1 | mask >&2 || true
  fi
  step "Removing project ${PROJECT} and its volume"
  compose down --volumes --remove-orphans --timeout 10 >/dev/null 2>&1 || true
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'status=$?; printf "FAIL: command failed at line %s: %s (exit %s)\n" "$LINENO" "$BASH_COMMAND" "$status" >&2; exit "$status"' ERR

# Repeat a command until it succeeds or TIMEOUT seconds pass.
wait_for() {
  local what="$1"
  shift
  local deadline=$((SECONDS + TIMEOUT))
  until "$@" >/dev/null 2>&1; do
    ((SECONDS < deadline)) || fail "timed out after ${TIMEOUT}s waiting for ${what}"
    sleep 1
  done
}

api_url() { echo "http://$(compose port api 8000)"; }

api() {
  local method="$1" path="$2"
  shift 2
  curl --silent --show-error --fail --max-time 10 -X "$method" \
    -H "X-API-Key: ${RELAYGRID_API_KEY}" -H "Content-Type: application/json" \
    "$@" "$(api_url)${path}"
}

json() { python3 -c "import json, sys; data = json.load(sys.stdin); print($1)"; }

applied_migrations() {
  compose exec -T postgres psql -U relaygrid -d relaygrid -tAc "SELECT count(*) FROM schema_migrations"
}

expected_migrations="$(find migrations -maxdepth 1 -name '*.sql' | wc -l | tr -d ' ')"

start_stack() {
  # --wait returns once PostgreSQL and the API pass their health checks. The
  # API runs `python -m app.db.migrate` before uvicorn starts, and its health
  # check calls /ready, which reads the migrated tables.
  compose up --detach --wait --wait-timeout "$TIMEOUT" --quiet-pull
  curl --silent --fail --max-time 5 "$(api_url)/ready" >/dev/null || fail "API /ready is not 200"
  step "Checking applied migrations"
  local applied
  applied="$(applied_migrations)"
  [[ "$applied" == "$expected_migrations" ]] ||
    fail "expected ${expected_migrations} applied migrations, found ${applied}"
  echo "migrations applied: ${applied}/${expected_migrations}; API ready"
  step "Waiting for worker metrics"
  wait_for "the worker to run" compose exec -T worker \
    python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9000/metrics', timeout=2)"
  echo "worker running"
}

step "Building images (project ${PROJECT})"
compose build --quiet

step "Starting the stack from a clean volume"
start_stack

step "Checking that requests without the API key are refused"
status="$(curl --silent --output /dev/null --write-out '%{http_code}' --max-time 5 "$(api_url)/v1/events")"
[[ "$status" == "401" ]] || fail "expected 401 without an API key, got ${status}"

step "Submitting one event"
event_id="$(api POST /v1/events -d "{\"event_type\": \"smoke.test\", \"payload\": {\"project\": \"${PROJECT}\"}}" | json 'data["id"]')"
echo "event ${event_id}"

delivered() { [[ "$(api GET "/v1/events/${event_id}" | json 'data["status"]')" == "delivered" ]]; }
wait_for "event ${event_id} to be delivered" delivered

attempts_before="$(api GET "/v1/events/${event_id}/attempts")"
echo "$attempts_before" | json '
"ok" if data and data[-1]["status"] == "delivered" and data[-1]["response_status"] == 204 else sys.exit("no delivered attempt")' >/dev/null ||
  fail "event ${event_id} has no delivered attempt: ${attempts_before}"
echo "attempts recorded: $(echo "$attempts_before" | json 'len(data)')"

received="$(compose exec -T smoke-sink python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/received', timeout=2).read().decode())")"
echo "$received" | EVENT_ID="$event_id" python3 -c '
import json, os, sys
bodies = json.load(sys.stdin)
sys.exit(0 if any(isinstance(b, dict) and b.get("id") == os.environ["EVENT_ID"] for b in bodies) else 1)' ||
  fail "the destination did not receive event ${event_id}"
echo "destination received event ${event_id}"

step "Stopping the stack and starting it again on the same volume"
compose down --timeout 30
start_stack

step "Checking the event and its attempts survived the restart"
[[ "$(api GET "/v1/events/${event_id}" | json 'data["status"]')" == "delivered" ]] ||
  fail "event ${event_id} is no longer delivered after the restart"
attempts_after="$(api GET "/v1/events/${event_id}/attempts")"
[[ "$(echo "$attempts_before" | json '[a["id"] for a in data]')" == "$(echo "$attempts_after" | json '[a["id"] for a in data]')" ]] ||
  fail "attempt history changed across the restart"
echo "event ${event_id} and its attempts are unchanged"

step "Compose smoke test passed"
