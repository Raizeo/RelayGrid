# Production Deployment Guide

This guide covers deploying RelayGrid with the Next.js console on **Vercel** (`https://relaygrid-frontend.vercel.app/`) and the **FastAPI API**, **background worker**, and **PostgreSQL 16** database on a dedicated HTTPS backend host.

> [!IMPORTANT]
> No backend URL is hardcoded or invented in this repository. Vercel must be configured with the real HTTPS URL of your deployed `relaygrid-api` service via the **server-only** `RELAYGRID_API_URL` variable (breaking change from `NEXT_PUBLIC_RELAYGRID_API_URL`).

## Production Architecture

```mermaid
flowchart LR
    Browser["Operator Browser"] -->|"HTTPS (same-origin)"| Vercel["Vercel Frontend<br/>/api/relaygrid proxy"]
    Vercel -->|"HTTPS + server-injected X-API-Key"| API["FastAPI Service<br/>relaygrid-api"]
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
| `RELAYGRID_API_URL` | `https://<your-deployed-api-domain>` | **Production** (server-only, no trailing slash) |
| `RELAYGRID_API_KEY` | Same secret as backend (optional) | **Production** (server-only, private deployments only) |
| `RELAYGRID_PROXY_ALLOW_WRITES` | `true` (optional; unset for read-only) | **Production** (private deployments only) |

> [!CAUTION]
> **Never** put `DATABASE_URL`, `POSTGRES_PASSWORD`, `RELAYGRID_API_KEY`, or signing secrets in any `NEXT_PUBLIC_*` variable or commit them to Git. Any `NEXT_PUBLIC_*` variable is embedded in client JavaScript. The proxy's `Origin` check is CSRF protection, not user authentication — keep any keyed deployment private.

## Migrations, Health, and Worker Lifecycle

1. **Migrations run before API startup:** Both `render.yaml` (`preDeployCommand`) and `docker-compose.prod.yml` (dedicated `migrate` service with `condition: service_completed_successfully`) run `python -m app.db.migrate`. Version tracking (`schema_migrations`) and a PostgreSQL advisory lock prevent duplicate or racing migrations.
2. **Health & Readiness:**
   - `/health` verifies database connectivity (`SELECT 1`).
   - `/ready` verifies the required schema tables/columns exist and gates traffic routing.
   - Both endpoints stay unauthenticated for load-balancer probes.
3. **Worker process:** Runs as a **separate** container/service from the API (`python -m app.worker.main`). Never run background workers inside Uvicorn worker processes.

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

Then open `https://relaygrid-frontend.vercel.app/settings` and click **Test connection** to verify `/health` and `/ready` through the server-side proxy.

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
3. **Frontend rollback (Vercel):** Open the Vercel project → *Deployments* → choose the previous healthy deployment → **Promote to Production**. If rolling back after changing `RELAYGRID_API_URL`, verify the target deployment's env vars match.
4. **Secret rotation:** Update `RELAYGRID_API_KEY` on both the API service and the frontend server environment (Vercel).

## Local Development

Local development uses `frontend/.env.local` copied from `frontend/.env.example` with `RELAYGRID_API_URL=http://127.0.0.1:8001` (and optionally `RELAYGRID_PROXY_ALLOW_WRITES=true` for creating/replaying events locally). Set `RELAYGRID_AUTH_DISABLED=true` in the backend `.env` for local-only dev, or set matching `RELAYGRID_API_KEY` values in both `.env` and `frontend/.env.local`.

## Required Maintainer Interventions

The repository cannot provision external accounts or secrets autonomously. To complete go-live:

1. **Choose hosting & provision PostgreSQL + API + worker:**
   - **Render:** Connect the repo in Render → *New Blueprint* → select `render.yaml` → approve billing/plan → supply `DELIVERY_URL` → copy the generated `relaygrid-api` HTTPS URL and `RELAYGRID_API_KEY`.
   - **VPS:** Provision a Linux host with Docker + Caddy/Nginx TLS, copy `infrastructure/production/.env.production.example` to `.env.production`, fill in secrets and `DELIVERY_URL`, and run `docker compose -f infrastructure/production/docker-compose.prod.yml --env-file infrastructure/production/.env.production up -d --build`.
2. **Configure Vercel:** Set `RELAYGRID_API_URL` (and, only for private deployments, `RELAYGRID_API_KEY` and `RELAYGRID_PROXY_ALLOW_WRITES`) under *Project → Settings → Environment Variables → Production*, then trigger a redeploy.
3. **Restrict `/metrics` & rotate secrets:** Block public access to `/metrics` at your ingress/firewall and store `RELAYGRID_API_KEY` in a password manager.
4. **Keep keyed deployments private:** The Next.js proxy prevents `RELAYGRID_API_KEY` from leaking to the browser, but does not add user login. Put private operator consoles behind SSO, VPN, or Vercel Deployment Protection.
