# Tenant Data Export and Deletion

This document describes the technical controls and policy boundaries implemented for tenant-scoped data exports and verifiable deletion jobs (`migrations/0005_tenant_data_jobs.sql`, `app/data_jobs.py`, `app/receiver/main.py`).

## Policy Boundaries

- This implementation provides technical controls only; it does **not** constitute compliance certification (such as GDPR, SOC 2, or ISO 27001).
- Operators are responsible for configuring retention windows, legal holds, backup expiry, and storage encryption appropriate to their environment.
- **Customer data deleted**: tenant-owned `events` and their cascaded `delivery_attempts`.
- **Security audit records retained**: `audit_logs` rows remain immutable for accountability. Job audit records contain only resource identifiers, bounded counts (`event_count`, `attempt_count`), and failure codes (`failure_code`)—never event payloads or API credentials.
- **Replay lineage**: `event.replayed` audit entries store only event UUIDs (`original_event_id`, `replayed_event_id`). After deletion of customer events, those UUID-only audit records remain without payload contents.
- **Destinations**: the repository currently has a single configured delivery URL and no per-tenant destination records; deletion jobs report `"destinations": 0`.

## Authentication and Isolation

- Out-of-band administration uses `X-Admin-Key` matching `RELAYGRID_ADMIN_API_KEY`:
  - `POST /v1/admin/tenants` creates a tenant and returns a one-time API key (`rgk_...`). Only the SHA-256 hash and prefix are stored in `api_credentials`.
  - `PUT /v1/admin/tenants/{tenant_id}/legal-hold` enables or disables legal hold for a tenant.
  - `POST /v1/admin/credentials/{credential_id}/revoke` revokes a credential and writes an `api_key.revoked` audit log.
- Tenant requests authenticate with `X-API-Key`. Events, attempts, audit logs, data jobs, and export artifacts are strictly scoped to the authenticated tenant's `tenant_id`.
- Only one active (`pending` or `processing`) data job is allowed per tenant at a time, enforced by the partial unique index `uq_data_jobs_one_active_per_tenant`.

## Job Lifecycle and Semantics

- States: `pending` → `processing` → `completed` | `failed`, and `completed` → `expired` (for exports after TTL).
- Processing is bounded to `JOB_BATCH_SIZE` (20) events per worker iteration using a durable `cursor_event_id` and lease (`JOB_LEASE_SECONDS` = 120s).
- **Exports** (`POST /v1/data-jobs` with `{"kind": "export"}`):
  - Writes deterministic NDJSON chunks (`chunk-NNNNNNNN.ndjson`) containing a single `metadata` header followed by `event`, `attempt`, and `replay_lineage` records up to `scope_before`.
  - Credentials (`api_credentials`, `RELAYGRID_API_KEY`, `RELAYGRID_ADMIN_API_KEY`) are never exported.
  - On completion, chunks are streamed into a single artifact with SHA-256 checksum (`artifact_sha256`), byte size (`artifact_bytes`), and a 24-hour expiry (`expires_at`).
  - `GET /v1/data-jobs/{job_id}/artifact` enforces tenant ownership and returns `ETag: "sha256-<hex>"`, or `410 Gone` once expired or removed.
  - Expired artifacts are cleaned up periodically by the worker (`cleanup_expired_exports`).
- **Deletions** (`POST /v1/data-jobs` with `{"kind": "delete", "confirm_delete": true}`):
  - Rejected with `422` if `confirm_delete` is not `true`.
  - Rejected with `409` if the tenant is under legal hold; if a legal hold is enabled after creation, the worker fails the job with `failure_code = "legal_hold"` rather than deleting data.
  - Deletes `delivery_attempts` and `events` in bounded batches, is idempotent on retry/re-run, and reports resource counts (`events`, `attempts`, `audit_records_retained`, `destinations`).
- **Failure handling**:
  - Exceptions never mark a job `completed`. Failed batches retry with exponential backoff until `JOB_MAX_ATTEMPTS` (5), after which the job transitions to `failed` with a `failure_code` and a `data.<kind>.failed` audit record.
