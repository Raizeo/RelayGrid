# Production Deployment Guide

This guide covers deploying RelayGrid with the Next.js console on **Vercel** (`https://relaygrid-frontend.vercel.app/`) and the **FastAPI API**, **background worker**, and **PostgreSQL 16** database on a dedicated HTTPS backend host.

> [!IMPORTANT]
> No backend URL is hardcoded or invented in this repository. Vercel must be configured with the real HTTPS URL of your deployed `relaygrid-api` service via `NEXT_PUBLIC_RELAYGRID_API_URL`.

## Production Architecture

```mermaid
flowchart LR
    Browser["Operator Browser"] -->|"HTTPS"| Vercel["Vercel Frontend<br/>relaygrid-frontend.vercel.app"]
    Browser -->|"HTTPS + X-API-Key<br/>(CORS restricted)"| API["FastAPI Service<br/>relaygrid-api"]
    API -->|"DATABASE_URL (TLS)"| DB[("PostgreSQL 16<br/>relaygrid-db")]
    Migrate["Migration Job<br/>app.db.migrate"] -.->|"Advisory Lock"| DB
    Worker["Background Worker<br/>app.worker.main"] -->|"FOR UPDATE SKIP LOCKED"| DB
    Worker -->|"Outbound HTTPS POST"| Target["DELIVERY_URL"]
```

## Recommended Hosting Strategy

| Option | Config File | Best For | Key Features |
| --- | --- | --- | --- |
| **Render Blueprint (recommended)** | [`render.yaml`](../../render.yaml) | Fast managed setup with zero VM ops | Managed PostgreSQL 16, automatic TLS, `preDeployCommand` migrations, `/ready` zero-downtime health checks, separate worker service, auto-generated `RELAYGRID_API_KEY` |
| **Self-hosted Docker Compose (VPS)** | [`infrastructure/production/docker-compose.prod.yml`](../../infrastructure/production/docker-compose.prod.yml) | Full infrastructure control / lower fixed cost | Dedicated `migrate` one-shot service, non-root `USER 10001`, `cap_drop: [ALL]`, `no-new-privileges`, loopback-bound DB & API behind Caddy/Nginx TLS |

Other Docker-capable PaaS hosts (Fly.io, Railway) work identically using the root [`Dockerfile`](../../Dockerfile) with three separate components: PostgreSQL 16, API web process, and worker background process.

### Cost & Operational Simplicity Notes

- **Render Blueprint (`render.yaml`):** Simplest zero-VM deployment. Managed PostgreSQL `basic-256mb` + `starter` web/worker services avoid sleep/expiry (note: Render's free Postgres tier expires after 30 days and free web services sleep when idle, delaying webhook ingestion).
- **Railway / Fly.io:** Comparable DX and usage-based pricing; ensure the worker service runs continuously (`min_machines_running = 1` on Fly) so queued events are claimed immediately.
- **Self-hosted VPS + Docker Compose:** Lowest fixed cost on a single Linux VM when paired with Caddy/Nginx TLS and scheduled `pg_dump` backups.

RelayGrid automatically normalizes PaaS `postgres://` and `postgresql://` connection strings to `postgresql+psycopg://` for SQLAlchemy 2 + `psycopg` v3.

For PostgreSQL dump/restore verification, disposable database setup, and
point-in-time recovery guidance, see the [backup and restore runbook](backup-restore.md).

## Environment Variable Matrix

### Backend API (`relaygrid-api`)

| Variable | Production Value | Notes |
| --- | --- | --- |
| `DATABASE_URL` | Managed PG16 connection string | Never exposed to Vercel/frontend |
| `RELAYGRID_API_KEY` | Random secret (`openssl rand -hex 32`) | Required; API fails closed at startup if unset/blank |
| `RELAYGRID_AUTH_DISABLED` | `false` | **Never** set to `true` in production |
| `ENABLE_TEST_WEBHOOK` | `false` | Disables dev sink route `POST /webhooks/test` (`404`) |
| `RELAYGRID_CORS_ORIGINS` | `https://relaygrid-frontend.vercel.app` | Exact HTTPS origins only (comma-separated); never `*` |
| `METRICS_ENABLED` | `true` | Restrict `/metrics` at network/proxy layer; do not expose publicly |
| `METRICS_ACCESS` | `public` | API `/metrics` policy: `public`, `api_key` (requires `RELAYGRID_API_KEY`; unauthenticated scrapes get a non-revealing `404`), or `disabled` (always `404`). `/health` and `/ready` stay public in every mode |

### Background Worker (`relaygrid-worker`)

| Variable | Production Value | Notes |
| --- | --- | --- |
| `DATABASE_URL` | Same PG16 instance as API | Uses PostgreSQL clock & `SKIP LOCKED` |
| `DELIVERY_URL` | Real HTTPS webhook endpoint | Required |
| `PROCESSING_LEASE_SECONDS` | `60` | Must exceed `DELIVERY_TIMEOUT_SECONDS + 1` |
| `WORKER_SHUTDOWN_GRACE_SECONDS` | `20` | Must be at least `DELIVERY_TIMEOUT_SECONDS` |
| `WORKER_STOP_GRACE_PERIOD` | `30s` | Must exceed the worker shutdown drain grace |
| `WORKER_METRICS_PORT` | `0` (Render) or `9000` (internal) | Avoid exposing worker port publicly |
| `WORKER_HEALTH_HOST` | `0.0.0.0` | Bind probes to the worker's private network interface |
| `WORKER_HEALTH_PORT` | `9001` | Keep private; must differ from the worker metrics port |
| `WORKER_HEALTH_MAX_STALL_SECONDS` | `35` | Must allow at least the delivery timeout plus polling interval |

### Frontend (Vercel Project Settings)

| Variable | Value | Scope |
| --- | --- | --- |
| `NEXT_PUBLIC_RELAYGRID_API_URL` | `https://<your-deployed-api-domain>` | **Production** (no trailing slash) |

> [!CAUTION]
> **Never** put `DATABASE_URL`, `POSTGRES_PASSWORD`, `RELAYGRID_API_KEY`, or signing secrets in any `NEXT_PUBLIC_*` variable or commit them to Git. Any `NEXT_PUBLIC_*` variable is embedded in client JavaScript.

## Migrations, Health, and Worker Lifecycle

1. **Migrations run before API startup:** Both `render.yaml` (`preDeployCommand`) and `docker-compose.prod.yml` (dedicated `migrate` service with `condition: service_completed_successfully`) run `python -m app.db.migrate`. Version tracking (`schema_migrations`) and a PostgreSQL advisory lock prevent duplicate or racing migrations.
2. **Health & Readiness:**
   - `/health` verifies database connectivity (`SELECT 1`).
   - `/ready` verifies the required schema tables/columns exist and gates traffic routing.
   - Both endpoints stay unauthenticated for load-balancer probes.
3. **Worker process:** Runs as a **separate** container/service from the API (`python -m app.worker.main`). Never run background workers inside Uvicorn worker processes.

## Operator Commands

`python -m app.ops` reads the queue straight from the database, for when the API is down, overloaded or out of reach. It needs the same environment as the worker, so the easiest place to run it is a worker container:

```bash
docker compose exec worker python -m app.ops queue-summary
docker compose exec worker python -m app.ops expired-leases --limit 20
docker compose exec worker python -m app.ops release-expired-leases
docker compose exec worker python -m app.ops release-expired-leases --apply
```

| Command | What it does |
| --- | --- |
| `queue-summary` | Counts events by status, due events and expired leases. Shows the age of the oldest due event, the most common error codes of the last 24 hours (`--window-hours`), the latest migration and the ones that are missing |
| `expired-leases` | Lists events that are still `processing` after `PROCESSING_LEASE_SECONDS`, the longest expired first |
| `release-expired-leases` | Shows what would happen to those events. With `--apply`, it does it |

- Workers take over expired leases by themselves. Release them by hand only if no worker is running, or to see what would happen.
- A released event goes back to `retry_scheduled` and is due at once. One that has used all of its attempts becomes `failed`. The open attempt is marked `interrupted`, as it is when a worker takes over.
- A worker that is slow but still alive may already have delivered the event, so the receiver can get it twice. That is the same with a worker that takes over.
- Only `--apply` writes. The other commands run in a read-only transaction on PostgreSQL. Events that a worker has locked are skipped.
- `--limit` is how many events one run lists or releases (50, at most 1000). `expired_leases` is always the full count.
- `--format json` is for scripts. Payloads, error texts, secrets and database addresses are never printed.

| Exit code | Meaning |
| --- | --- |
| `0` | Done |
| `1` | Settings are missing or wrong, or the database could not be used |
| `2` | Wrong arguments |
| `3` | There is an expired lease, and `--fail-on-expired` was given to `queue-summary` or `expired-leases` |

## External Ed25519 Audit Checkpoints

To protect against full-database audit-log rewrites by a compromised DBA, periodically sign and export external Ed25519 checkpoints and store the resulting manifests in external WORM/append-only storage (S3 Object Lock, immutable backup bucket, or signed Git tags):

1. **Key generation (out-of-band, never stored in PostgreSQL):**
   ```bash
   openssl genpkey -algorithm Ed25519 -out /etc/relaygrid/audit-signing-v1.pem
   chmod 0600 /etc/relaygrid/audit-signing-v1.pem
   openssl pkey -in /etc/relaygrid/audit-signing-v1.pem -pubout -out /etc/relaygrid/trusted-keys/v1.pem
   ```
   On POSIX systems, `audit_checkpoint sign` fails closed if the private key is group- or world-readable.
2. **Sign and export a checkpoint manifest:**
   ```bash
   export AUDIT_CHECKPOINT_SIGNING_KEY_PATH=/etc/relaygrid/audit-signing-v1.pem
   python -m app.db.audit_checkpoint sign --out /var/backups/audit/cp-0001.json --append-db
   ```
   Copy `/var/backups/audit/cp-0001.json` immediately to external WORM storage.
3. **Key rotation (zero-downtime overlapping trust):**
   - Generate `audit-signing-v2.pem` and place `v2.pem` alongside `v1.pem` in `/etc/relaygrid/trusted-keys/`.
   - Each manifest records `key_id` (the SHA-256 fingerprint of the DER public key), so older manifests signed by `v1` and newer manifests signed by `v2` both verify while both public keys remain in the trusted keyring directory.
4. **Offline & disaster-recovery verification:**
   ```bash
   # Offline cryptographic verification (signature, canonical JSON, key_id, linkage):
   python -m app.db.audit_checkpoint verify \
     --manifest /var/backups/audit/cp-0002.json \
     --prev-manifest /var/backups/audit/cp-0001.json \
     --trusted-keys /etc/relaygrid/trusted-keys/

   # Online verification against live or restored PostgreSQL:
   python -m app.db.audit_checkpoint verify \
     --manifest /var/backups/audit/cp-0002.json \
     --trusted-keys /etc/relaygrid/trusted-keys/ \
     --check-db
   ```
   Exit codes: `0` valid, `1` operational/config error, `2` invalid arguments, `3` signature/format failure, `4` untrusted/missing `key_id`, `5` checkpoint-chain or database `head_hash` mismatch.

## Post-Deployment Verification Checklist

Replace `<API_URL>` with your deployed HTTPS backend URL:

```bash
# 1. Liveness & readiness
curl -sf "<API_URL>/health"
curl -sf "<API_URL>/ready"

# 2. Confirm fail-closed authentication (must return HTTP 401)
curl -i "<API_URL>/v1/events"

# 3. Confirm CORS preflight allows only the production frontend origin
curl -i -X OPTIONS "<API_URL>/v1/events" \
  -H "Origin: https://relaygrid-frontend.vercel.app" \
  -H "Access-Control-Request-Method: GET" \
  -H "Access-Control-Request-Headers: X-API-Key"

# 4. Confirm dev test webhook is disabled (must return HTTP 404)
curl -i -X POST "<API_URL>/webhooks/test" \
  -H "Content-Type: application/json" -d '{}'

# 5. Authenticated smoke test
curl -sf "<API_URL>/v1/system/info" -H "X-API-Key: <RELAYGRID_API_KEY>"
```

Then open `https://relaygrid-frontend.vercel.app/settings`, enter your `RELAYGRID_API_KEY` (held strictly in tab memory until server-side proxy `#40` lands), and click **Save & test connection**.

You can run the same checks automatically with [`scripts/verify_production.sh`](../../scripts/verify_production.sh):

```bash
API_URL="<API_URL>" \
FRONTEND_ORIGIN="https://relaygrid-frontend.vercel.app" \
RELAYGRID_API_KEY="<RELAYGRID_API_KEY>" \
./scripts/verify_production.sh
```

## Rollback Procedure

1. **API / Worker rollback:**
   - **Render:** Open `relaygrid-api` / `relaygrid-worker` → *Events* → click **Rollback** on the last known healthy deploy.
   - **Docker Compose:** Check out the previous known-good Git commit/tag and run `docker compose -f infrastructure/production/docker-compose.prod.yml --env-file infrastructure/production/.env.production up -d --build api worker`.
2. **Database migrations:** Current migrations (`0001_durable_delivery.sql`, `0002_trace_context.sql`) are **additive**, so rolling back the API or worker code does not require dropping columns or tables. Never run destructive rollbacks without a verified `pg_dump` backup.
3. **Frontend rollback (Vercel):** Open the Vercel project → *Deployments* → choose the previous healthy deployment → **Promote to Production**. If rolling back after changing `NEXT_PUBLIC_RELAYGRID_API_URL`, verify the target deployment's env vars match.
4. **Secret rotation:** Update `RELAYGRID_API_KEY` on the API service first; active sessions receive `401` immediately until operators re-enter the new key.

## Local Development

Local development is unchanged: copy `.env.example` to `.env` (with `RELAYGRID_AUTH_DISABLED=true` for local-only dev) and `frontend/.env.example` to `frontend/.env.local`. On `localhost` / `127.0.0.1`, the frontend continues to default to `http://localhost:8001`. On hosted domains (like Vercel), the frontend **never** falls back to `http://localhost:8001` if `NEXT_PUBLIC_RELAYGRID_API_URL` is unset.

## Required Maintainer Interventions

The repository cannot provision external accounts or secrets autonomously. To complete go-live:

1. **Choose hosting & provision PostgreSQL + API + worker:**
   - **Render:** Connect the repo in Render → *New Blueprint* → select `render.yaml` → approve billing/plan → supply `DELIVERY_URL` → copy the generated `relaygrid-api` HTTPS URL and `RELAYGRID_API_KEY`.
   - **VPS:** Provision a Linux host with Docker + Caddy/Nginx TLS, copy `infrastructure/production/.env.production.example` to `.env.production`, fill in secrets and `DELIVERY_URL`, and run `docker compose -f infrastructure/production/docker-compose.prod.yml --env-file infrastructure/production/.env.production up -d --build`.
2. **Configure Vercel:** Set `NEXT_PUBLIC_RELAYGRID_API_URL` to the real HTTPS API URL under *Project → Settings → Environment Variables → Production*, then trigger a redeploy.
3. **Restrict `/metrics` & rotate secrets:** Block public access to `/metrics` at your ingress/firewall — or set `METRICS_ACCESS=api_key`/`disabled` on the API service so unauthenticated requests receive a non-revealing `404` (validate with `METRICS_ACCESS=... ./scripts/verify_production.sh`) — and store `RELAYGRID_API_KEY` in a password manager.
4. **Long-term auth hardening:** Prioritize issue `#40` (server-side Next.js proxy boundary) so operators do not paste `RELAYGRID_API_KEY` into the browser console.
