# PostgreSQL backup and restore verification

RelayGrid uses additive, versioned migrations. A backup is only useful if it
can be restored into a clean database, migrated, and served by the API. The
smoke script verifies that path with PostgreSQL's custom-format tools:

1. Apply pending migrations to the source database.
2. Add five uniquely tagged events spanning pending, processing,
   retry-scheduled, delivered, and failed states, with delivery attempts.
3. Create a `pg_dump --format=custom` backup.
4. Restore into a separate, empty target database without dropping objects.
5. Run RelayGrid migrations against the restored database and compare row
   counts, event IDs, payloads, statuses, idempotency keys, attempts, and schema.
6. Start the API against the restored database and verify `/ready` and
   `GET /v1/events`.

The temporary tagged rows are deleted from the source when the script exits;
the restored target is left populated for inspection. The source still needs
to be a disposable verification database because the script applies pending
migrations. Do not point it at a production database. The target must be a
separate empty database; the script fails without removing any existing target
objects. It never invokes `pg_restore --clean`.

## Local Docker Compose

Start the PostgreSQL service and create dedicated source and empty restore
databases. These commands assume the Compose database user has `CREATEDB`:

```sh
docker compose up -d postgres
docker compose exec -T postgres createdb -U relaygrid relaygrid_backup_source
docker compose exec -T postgres createdb -U relaygrid relaygrid_restore
```

Use a dedicated source database and the fresh restore database. Replace the
placeholder password with the value configured in `.env`; URL-encode reserved
characters in credentials.

```sh
DATABASE_URL='postgresql://relaygrid:<password>@127.0.0.1:5433/relaygrid_backup_source' \
RESTORE_DATABASE_URL='postgresql://relaygrid:<password>@127.0.0.1:5433/relaygrid_restore' \
bash scripts/verify_backup_restore.sh
```

The script needs `pg_dump`, `pg_restore`, `psql`, Python application
dependencies, and `curl`. Set `BACKUP_RESTORE_SEED_EVENTS=false` to verify a
database whose schema is migrated but whose `events` table is empty. That mode
fails if the source contains events. `API_PORT` can select another local port.

## External or managed PostgreSQL

Create a disposable source database and a separate, empty restore database
with the same PostgreSQL major version. Provide standard libpq connection URLs
through the environment; use the TLS options required by the provider:

```sh
export DATABASE_URL='postgresql://<user>:<encoded-password>@<source-host>:5432/<source-db>?sslmode=require'
export RESTORE_DATABASE_URL='postgresql://<user>:<encoded-password>@<restore-host>:5432/<restore-db>?sslmode=require'
bash scripts/verify_backup_restore.sh
```

Keep the URLs in a secret manager or a protected environment file, and do not
enable shell tracing when handling credentials. The script does not print the
URLs or pass them to application output. The account needs permission to read
the source schema and data, create the dump, restore into the target, and run
RelayGrid migrations on both databases.

To verify an empty-data backup, use a separate migrated source database with
no events and a separate empty target:

```sh
BACKUP_RESTORE_SEED_EVENTS=false \
DATABASE_URL="$EMPTY_SOURCE_DATABASE_URL" \
RESTORE_DATABASE_URL="$EMPTY_TARGET_DATABASE_URL" \
bash scripts/verify_backup_restore.sh
```

## Operational backups and point-in-time recovery

Run regular encrypted backups under the database provider's recommended
retention policy, and periodically restore them into an isolated database
using this smoke path. For managed PostgreSQL, enable automated backups and
retain write-ahead logs for point-in-time recovery (PITR) where the service
supports it. Record the recovery-point objective, retention window, restore
owner, and the provider-specific PITR procedure in the operational runbook.
Test PITR separately: this script validates a logical `pg_dump` round trip and
does not configure provider backups, WAL archiving, or PITR.
