#!/usr/bin/env bash
set -euo pipefail

# Read-only post-deployment smoke test for a live RelayGrid backend.
# Usage:
#   API_URL="https://api.example.com" \
#   FRONTEND_ORIGIN="https://relaygrid-frontend.vercel.app" \
#   METRICS_ACCESS="api_key" \
#   RELAYGRID_API_KEY="..." \
#   ./scripts/verify_production.sh
#
# METRICS_ACCESS is the operator's intended /metrics exposure policy
# (public | api_key | disabled, default public). The checks below assert the
# deployment matches it, so accidental public exposure fails loudly while
# intentional public exposure is reported as such. Set METRICS_ENABLED=false
# when the deployment disables metrics entirely (all /metrics checks then expect 404).

API_URL="${API_URL:-}"
FRONTEND_ORIGIN="${FRONTEND_ORIGIN:-https://relaygrid-frontend.vercel.app}"

if [[ -z "${API_URL}" ]]; then
  echo "ERROR: API_URL is required (e.g. https://relaygrid-api.onrender.com)" >&2
  exit 1
fi
API_URL="${API_URL%/}"

if [[ "${API_URL}" != https://* ]]; then
  echo "WARNING: API_URL is not HTTPS (${API_URL}); HTTPS origins like Vercel will block it." >&2
fi

check_status() {
  local label="$1"
  local expected="$2"
  shift 2
  local status
  status="$(curl -sS -o /dev/null -w "%{http_code}" --max-time 10 "$@")"
  if [[ "${status}" != "${expected}" ]]; then
    echo "FAIL: ${label} returned HTTP ${status} (expected ${expected})" >&2
    exit 1
  fi
  echo "OK:   ${label} (HTTP ${status})"
}

check_status "GET /health" "200" "${API_URL}/health"
check_status "GET /ready" "200" "${API_URL}/ready"

check_metrics_denied() {
  local label="$1"
  check_status "${label} GET /metrics" "404" "${API_URL}/metrics"
  if [[ -n "${RELAYGRID_API_KEY:-}" ]]; then
    check_status "${label} Authenticated GET /metrics" "404" \
      -H "X-API-Key: ${RELAYGRID_API_KEY}" "${API_URL}/metrics"
  fi
}

METRICS_ENABLED="${METRICS_ENABLED:-true}"
case "${METRICS_ENABLED}" in
  true|1|yes|on)
    METRICS_ACCESS="${METRICS_ACCESS:-public}"
    case "${METRICS_ACCESS}" in
      public)
        check_status "GET /metrics (intentionally public, METRICS_ACCESS=${METRICS_ACCESS})" "200" "${API_URL}/metrics"
        ;;
      disabled)
        check_metrics_denied "GET /metrics (disabled, METRICS_ACCESS=${METRICS_ACCESS})"
        ;;
      api_key)
        check_status "Unauthenticated GET /metrics (METRICS_ACCESS=api_key)" "404" "${API_URL}/metrics"
        if [[ -n "${RELAYGRID_API_KEY:-}" ]]; then
          check_status "Authenticated GET /metrics (METRICS_ACCESS=api_key)" "200" \
            -H "X-API-Key: ${RELAYGRID_API_KEY}" "${API_URL}/metrics"
        else
          echo "SKIP: Set RELAYGRID_API_KEY to verify authenticated /metrics access."
        fi
        ;;
      *)
        echo "ERROR: METRICS_ACCESS must be public, api_key, or disabled (got '${METRICS_ACCESS}')" >&2
        exit 1
        ;;
    esac
    ;;
  false|0|no|off)
    check_metrics_denied "GET /metrics (METRICS_ENABLED=${METRICS_ENABLED})"
    ;;
  *)
    echo "ERROR: METRICS_ENABLED must be a boolean (got '${METRICS_ENABLED}')" >&2
    exit 1
    ;;
esac
check_status "Unauthenticated GET /v1/events (fail-closed)" "401" "${API_URL}/v1/events"
check_status "Disabled dev sink POST /webhooks/test" "404" \
  -X POST -H "Content-Type: application/json" -d '{}' "${API_URL}/webhooks/test"

preflight_headers="$(curl -sS -i --max-time 10 -X OPTIONS \
  -H "Origin: ${FRONTEND_ORIGIN}" \
  -H "Access-Control-Request-Method: GET" \
  -H "Access-Control-Request-Headers: X-API-Key" \
  "${API_URL}/v1/events")"
if ! grep -qi "^access-control-allow-origin: ${FRONTEND_ORIGIN}" <<<"${preflight_headers}"; then
  echo "FAIL: CORS preflight missing Access-Control-Allow-Origin: ${FRONTEND_ORIGIN}" >&2
  exit 1
fi
echo "OK:   CORS preflight allows ${FRONTEND_ORIGIN}"

if [[ -n "${RELAYGRID_API_KEY:-}" ]]; then
  check_status "Authenticated GET /v1/system/info" "200" \
    -H "X-API-Key: ${RELAYGRID_API_KEY}" "${API_URL}/v1/system/info"
  check_status "Authenticated GET /v1/events" "200" \
    -H "X-API-Key: ${RELAYGRID_API_KEY}" "${API_URL}/v1/events"
  check_status "Authenticated GET /v1/analytics/summary?range=7d" "200" \
    -H "X-API-Key: ${RELAYGRID_API_KEY}" "${API_URL}/v1/analytics/summary?range=7d"
  check_status "Authenticated GET /v1/schemas" "200" \
    -H "X-API-Key: ${RELAYGRID_API_KEY}" "${API_URL}/v1/schemas"
  check_status "Authenticated GET /v1/audit-logs" "200" \
    -H "X-API-Key: ${RELAYGRID_API_KEY}" "${API_URL}/v1/audit-logs"
else
  echo "SKIP: Set RELAYGRID_API_KEY to verify authenticated /v1 endpoints."
fi

echo "All production checks passed for ${API_URL}."
