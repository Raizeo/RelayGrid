# RelayGrid Frontend

Next.js dashboard for inspecting, monitoring, and replaying RelayGrid webhook events.

## Server-Side API Proxy

All browser API calls go through the same-origin proxy at `/api/relaygrid/[...path]`:

- `GET /health`
- `GET /ready`
- `GET /v1/system/info`
- `GET /v1/events`
- `POST /v1/events` *(requires `RELAYGRID_PROXY_ALLOW_WRITES=true` + same-origin `Origin`)*
- `GET /v1/events/:id` *(UUID validated)*
- `GET /v1/events/:id/attempts` *(UUID validated)*
- `POST /v1/events/:id/replay` *(UUID validated; requires `RELAYGRID_PROXY_ALLOW_WRITES=true` + same-origin `Origin`)*
- `GET /v1/attempts`
- `GET /v1/analytics/summary`

Unknown paths return `404` (traversal segments like `..`, `%2e`, `%2f`, and `%5c` are rejected). Disallowed HTTP methods on allowlisted paths return `405` with an `Allow` header.

Only `Content-Type`, `Accept`, `X-Request-ID`, and `Idempotency-Key` are forwarded from the browser to the backend. Browser-supplied `X-API-Key` headers and cookies are never passed through.

## Environment Variables

> **Breaking change:** `NEXT_PUBLIC_RELAYGRID_API_URL` has been replaced by the server-only `RELAYGRID_API_URL`. Update local `.env.local` files and hosting environment variables (such as Vercel).

| Variable | Required | Purpose |
| --- | --- | --- |
| `RELAYGRID_API_URL` | Yes | Base URL of the RelayGrid FastAPI backend (e.g. `http://127.0.0.1:8001` or `https://api.example.com`). Server-only. |
| `RELAYGRID_API_KEY` | No | Injected server-side as `X-API-Key`. Leave unset for public demos or `RELAYGRID_AUTH_DISABLED=true` local dev. Never prefix with `NEXT_PUBLIC_`. |
| `RELAYGRID_PROXY_ALLOW_WRITES` | No | Set to `true` to allow `POST /v1/events` and `POST /v1/events/:id/replay` through the proxy. Defaults to disabled (read-only). |

### Security Notice

The proxy's `Origin` check protects against cross-site browser requests (CSRF) — it is **not** user authentication. Anyone who can reach a deployment that holds `RELAYGRID_API_KEY` (and especially one with `RELAYGRID_PROXY_ALLOW_WRITES=true`) can act with that key. Keep keyed deployments private (behind VPN, SSO, or deployment protection), and leave both `RELAYGRID_API_KEY` and `RELAYGRID_PROXY_ALLOW_WRITES` unset on public demos.

## Getting Started

1. Copy `.env.example` to `.env.local` and set `RELAYGRID_API_URL`:

   ```bash
   cp .env.example .env.local
   ```

2. Install dependencies and start the dev server:

   ```bash
   npm install
   npm run dev
   ```

3. Open [http://localhost:3000](http://localhost:3000).

## Verification

```bash
npm run lint
npx tsc --noEmit
npm test
RELAYGRID_API_KEY="relaygrid-canary-secret-do-not-leak" npm run build
RELAYGRID_API_KEY="relaygrid-canary-secret-do-not-leak" npm run check:leak
```
