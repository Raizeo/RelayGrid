# Contributing to RelayGrid

Thanks for helping improve RelayGrid. This guide covers the current project setup and the path from an issue to a reviewed pull request.

## Project overview

RelayGrid accepts webhook events through a FastAPI API, stores them in PostgreSQL, and delivers them asynchronously through a Python worker. It records delivery attempts, retries eligible failures, and provides event inspection and replay endpoints. A Next.js dashboard is also present: the Events view uses the API, while several other views still contain prototype data or simulated actions.

## Tests

`pytest` runs on SQLite and needs no server. Tests with the `postgres` marker are
skipped until `TEST_DATABASE_URL` is set. Start a server that is only for them:

```bash
docker run -d --rm --name relaygrid-test -e POSTGRES_PASSWORD=test -p 127.0.0.1:5434:5432 postgres:16-alpine
TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:5434/postgres pytest
docker stop relaygrid-test
```

Each test creates a schema of its own in that database and drops it afterwards, so
the user needs the right to create one. If the server can't be reached, the tests
fail instead of being skipped. `pytest -m postgres` runs only these.

A test that uses the `database` fixture runs on SQLite and on PostgreSQL. Take the
`postgres` fixture for locks, concurrency, and the migration.

The main components are:

- **API and worker:** Python 3.12, FastAPI, SQLAlchemy, HTTPX, and psycopg.
- **Database:** PostgreSQL 16 for the running application. The default automated tests use SQLite; tests marked `postgres` cover PostgreSQL-specific behaviour.
- **Frontend:** Node.js 22, Next.js, React, TypeScript, Tailwind CSS, and Recharts.
- **Local infrastructure:** Docker Compose.

The API persists an event before delivery. The separate worker claims pending events and posts them to the single configured `DELIVERY_URL`. Delivery is at least once; consumers should handle duplicate requests. Tenant isolation and persisted destination management are not implemented.

## Prerequisites

- Git.
- Python 3.12 and `venv`/`pip`.
- Node.js 22 and npm (the frontend lockfile is `frontend/package-lock.json`).
- Docker with the Docker Compose plugin, for local PostgreSQL or the full containerized stack.
- `curl`, for the health checks below.

## Local development setup

### Fork and clone

1. Fork [Raizeo/RelayGrid](https://github.com/Raizeo/RelayGrid) on GitHub.
2. Clone your fork and add the upstream repository:

```bash
git clone https://github.com/YOUR_GITHUB_USERNAME/RelayGrid.git
cd RelayGrid
git remote add upstream https://github.com/Raizeo/RelayGrid.git
```

### Configure environment and start PostgreSQL

```bash
cp .env.example .env
```

Edit `.env` and replace the sample database password with a private local value. The example `DATABASE_URL` must use the same password. Compose reads `.env` automatically; Python loads it through `python-dotenv`.

Start PostgreSQL:

```bash
docker compose up -d postgres
docker compose ps postgres
```

PostgreSQL is exposed only on `127.0.0.1:5433`. The API is exposed at `127.0.0.1:8001` when run locally or with Compose. To run the API and worker in containers instead of separate local processes, use `docker compose up --build -d`.

### Set up and run the backend

In the repository root:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
python -m app.db.migrate
uvicorn app.receiver.main:app --reload --port 8001
```

In a second terminal, activate the same virtual environment and run the worker:

```bash
source .venv/bin/activate
python -m app.worker.main
```

The worker uses `DELIVERY_URL` (default `http://127.0.0.1:8001/webhooks/test`). For a real local receiver, set it to a reachable endpoint in `.env` before starting the worker.

### Set up and run the frontend

In a separate terminal:

```bash
cd frontend
npm ci
npm run dev
```

Open <http://localhost:3000>. The frontend API client defaults to the local API at `http://localhost:8001`; `RELAYGRID_CORS_ORIGINS` defaults to `http://localhost:3000`.

### Check service health

With the API running:

```bash
curl -fsS http://127.0.0.1:8001/health
curl -fsS http://127.0.0.1:8001/ready
```

`/health` reports API/database connectivity and `/ready` also checks that the expected database schema is available. If either command fails, check `docker compose ps`, PostgreSQL logs (`docker compose logs postgres`), API startup output, the password and `DATABASE_URL` in `.env`, and whether port 5433 or 8001 is already in use.

### Common setup problems

- **Database connection refused:** wait for PostgreSQL to become healthy with `docker compose ps`; confirm that `DATABASE_URL` uses port `5433` for a host process (Compose services use port `5432` internally).
- **Authentication failed:** make `POSTGRES_PASSWORD` and the password in `DATABASE_URL` match, then recreate the local database container only if you understand that its persistent volume may contain data.
- **Schema is missing:** run `python -m app.db.migrate` after PostgreSQL is ready. Compose runs this migration before starting its API container.
- **Port already allocated:** stop the other service or update the host port mapping in `compose.yaml` and use the new port consistently.
- **Frontend dependencies fail:** use Node.js 22 and run `npm ci` from `frontend/`, where the lockfile is stored.

## Branch naming and commits

Use a focused branch with a descriptive name, such as `feat/short-description`,
`fix/short-description`, `docs/short-description`, or `test/short-description`.
Use a Conventional Commit prefix such as `feat:`, `fix:`, `docs:`, `test:`,
`refactor:`, or `chore:`.

## Contribution workflow

1. **Find an issue.** Review [open issues](https://github.com/Raizeo/RelayGrid/issues) and the [roadmap](ROADMAP.md). Check for existing work before proposing a duplicate.
2. **Discuss the work first.** Comment on the issue with your approach and any questions before beginning. Wait for a maintainer to confirm scope and assign the issue to you.
3. **Create a focused branch** from the current default branch, `feat/durable-delivery`. The GitHub repository currently has no remote `main` branch. If a maintainer changes the base branch, follow the updated repository guidance. Create your branch with:

   ```bash
   git fetch upstream
   git switch -c feat/short-description upstream/feat/durable-delivery
   ```

   Use `feat/short-description`, `fix/short-description`, `docs/short-description`, or `test/short-description` as appropriate.
4. **Implement the agreed change.** Keep the diff focused and update tests and documentation that describe changed behaviour.
5. **Run relevant checks** before committing:

   ```bash
   # Backend (from the repository root)
   ruff check app benchmarks tests
   pytest

   # Frontend (from frontend/)
   npm run lint
   npx tsc --noEmit
   npm run build
   ```

   The backend test suite uses SQLite and does not require Docker or PostgreSQL. Run PostgreSQL-backed manual checks when a change specifically concerns production database behaviour.
6. **Commit clearly.** Use a short message describing the change, for example `docs: clarify local setup` or `fix: preserve event idempotency`.
7. **Open a pull request** against `feat/durable-delivery`, reference the issue (for example, `Closes #123`), and fill in the pull request template with checks and evidence. Confirm the base branch in GitHub before submitting.
8. **Address review feedback.** Reply to reviewer questions, push follow-up commits to the same branch, and rerun relevant checks until the PR is ready.

## Code quality standards

- **Python:** follow the existing FastAPI and SQLAlchemy patterns, use clear types and names, and keep `ruff check app benchmarks tests` clean.
- **TypeScript and React:** follow the existing Next.js structure and types; keep `npm run lint`, `npx tsc --noEmit`, and the production build clean.
- **API design:** preserve existing contracts where possible, validate inputs, use consistent response and error shapes, and document new endpoints or parameters.
- **Database changes:** add migrations for schema changes, make them safe for existing data, and test upgrade behaviour. Do not rely on recreating a developer database.
- **Errors and logging:** return useful errors without exposing internals. Logs should help diagnose failures but must not include API keys, secrets, or sensitive payload data.
- **Security:** validate untrusted input, protect credentials, and consider SSRF when accepting or changing webhook destinations.
- **Testing:** add deterministic tests for new behaviour and regressions. Avoid external network dependencies in unit tests.
- **Documentation:** update setup, API, or configuration docs when behaviour or commands change. Clearly distinguish implemented behaviour from planned work.

## Pull request requirements

Every PR should reference its issue, explain what changed and why, and include the commands run with their results. Add screenshots for relevant UI changes, describe database migration impact and breaking changes, and mention security implications where applicable. Keep unrelated cleanup out of the change and update documentation when needed.

## Community

Be welcoming, respectful, and professional. Assume good intent, give actionable feedback, and follow the [Code of Conduct](CODE_OF_CONDUCT.md). For security-sensitive reports, follow [SECURITY.md](SECURITY.md) instead of posting exploit details publicly.
