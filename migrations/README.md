# Database Migrations

SQL migrations in this directory are applied in sorted filename order by `python -m app.db.migrate` and recorded by exact filename in `schema_migrations`.

## Naming Convention

Every migration file must match:

```text
^[0-9]{4}_[a-z0-9_]+\.sql$
```

Use a unique 4-digit sequence prefix (lowercase ASCII letters, digits, and underscores only). Only `README.md` is permitted alongside `.sql` files in this directory.

`tests/test_migrate.py` runs `validate_migration_filenames()` in CI to reject malformed names, unexpected files, and new duplicate numeric prefixes.

## Legacy `0005_*` Collisions

Three historical migrations share the `0005_` prefix because parallel pull requests merged before uniqueness checks existed. **Do not rename or edit them**, as existing deployments record these exact filenames in `schema_migrations`.

Because `app/db/migrate.py` applies files via `sorted(directory.glob("*.sql"))`, their exact applied order is:

1. `0005_payload_digest.sql`
2. `0005_replay_idempotency.sql`
3. `0005_timestamp_invariants.sql`

These three filenames are explicitly grandfathered in `LEGACY_DUPLICATE_PREFIX_FILES["0005"]`. Adding any fourth `0005_*.sql` file fails CI.

Prefix `0006` was intentionally skipped so the next migration (`0007_event_schema_registry.sql`) stayed clearly ordered after the `0005_*` trio.

## Choosing the Next Prefix

Check the highest existing 4-digit prefix in `migrations/` **and** any open PRs targeting `feat/durable-delivery`, then increment by `1` (starting at `0008_` after `0007_event_schema_registry.sql`).
