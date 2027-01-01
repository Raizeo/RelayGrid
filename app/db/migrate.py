from pathlib import Path

import psycopg
from sqlalchemy.engine import make_url

from app.db.database import DATABASE_URL

MIGRATIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version varchar(255) PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""
LOCK_SQL = "SELECT pg_advisory_lock(hashtext('relaygrid.migrations:' || current_schema()))"
UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext('relaygrid.migrations:' || current_schema()))"


def split_statements(sql: str) -> list[str]:
    """Split a SQL migration file into non-empty statements."""
    return [statement.strip() for statement in sql.split(";") if statement.strip()]


def _table_exists(connection: psycopg.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT EXISTS ("
        "  SELECT 1 FROM information_schema.tables "
        "  WHERE table_schema = current_schema() AND table_name = %s"
        ")",
        (table_name,),
    ).fetchone()
    return bool(row and row[0])


def _column_exists(connection: psycopg.Connection, table_name: str, column_name: str) -> bool:
    row = connection.execute(
        "SELECT EXISTS ("
        "  SELECT 1 FROM information_schema.columns "
        "  WHERE table_schema = current_schema() AND table_name = %s AND column_name = %s"
        ")",
        (table_name, column_name),
    ).fetchone()
    return bool(row and row[0])


def _index_exists(connection: psycopg.Connection, table_name: str, index_name: str) -> bool:
    row = connection.execute(
        "SELECT EXISTS ("
        "  SELECT 1 FROM pg_indexes "
        "  WHERE schemaname = current_schema() AND tablename = %s AND indexname = %s"
        ")",
        (table_name, index_name),
    ).fetchone()
    return bool(row and row[0])


def _adopt_existing_schema(connection: psycopg.Connection, available: list[str]) -> set[str]:
    """Record already-present baseline migrations on pre-tracking installations."""
    adopted: set[str] = set()
    has_0001 = (
        _table_exists(connection, "events")
        and _table_exists(connection, "delivery_attempts")
        and _column_exists(connection, "events", "processing_started_at")
        and _column_exists(connection, "events", "idempotency_key")
        and _column_exists(connection, "events", "request_id")
    )
    if has_0001 and "0001_durable_delivery.sql" in available:
        adopted.add("0001_durable_delivery.sql")
        if _column_exists(connection, "events", "traceparent") and "0002_trace_context.sql" in available:
            adopted.add("0002_trace_context.sql")
        if (
            _column_exists(connection, "events", "error_code")
            and _column_exists(connection, "delivery_attempts", "error_code")
            and "0003_delivery_error_codes.sql" in available
        ):
            adopted.add("0003_delivery_error_codes.sql")

    has_audit_logs = _table_exists(connection, "audit_logs") and all(
        _column_exists(connection, "audit_logs", column)
        for column in (
            "id",
            "occurred_at",
            "action",
            "resource_type",
            "resource_id",
            "actor_id",
            "request_id",
            "metadata",
        )
    )
    if has_0001 and has_audit_logs and "0004_security_audit_log.sql" in available:
        adopted.add("0004_security_audit_log.sql")

    has_composite_indexes = has_0001 and all(
        _index_exists(connection, table_name, index_name)
        for table_name, index_name in (
            ("events", "ix_events_created_at_id"),
            ("events", "ix_events_status_created_at_id"),
            ("events", "ix_events_attempts_created_at_id"),
            ("delivery_attempts", "ix_delivery_attempts_started_at_attempt_number_id"),
            ("delivery_attempts", "ix_delivery_attempts_status_started_at_attempt_number_id"),
        )
    )
    if has_composite_indexes and "0005_composite_event_attempt_indexes.sql" in available:
        adopted.add("0005_composite_event_attempt_indexes.sql")

    if adopted:
        with connection.transaction():
            for version in sorted(adopted):
                connection.execute(
                    "INSERT INTO schema_migrations (version) VALUES (%s) ON CONFLICT (version) DO NOTHING",
                    (version,),
                )
    return adopted


def migrate(migration_dir: Path | None = None, dsn: str | None = None) -> list[str]:
    """Apply unrecorded SQL migrations serially and return the newly applied versions."""
    target_dsn = dsn or make_url(DATABASE_URL).set(drivername="postgresql").render_as_string(hide_password=False)
    directory = migration_dir or Path(__file__).resolve().parents[2] / "migrations"
    migrations = sorted(directory.glob("*.sql"))
    available_names = [path.name for path in migrations]
    applied_now: list[str] = []

    with psycopg.connect(target_dsn, autocommit=True) as connection:
        connection.execute(LOCK_SQL)
        try:
            with connection.transaction():
                connection.execute(MIGRATIONS_TABLE_SQL)

            recorded = {
                row[0]
                for row in connection.execute("SELECT version FROM schema_migrations").fetchall()
            }
            if not recorded:
                recorded = _adopt_existing_schema(connection, available_names)

            for migration in migrations:
                if migration.name in recorded:
                    continue
                sql = migration.read_text(encoding="utf-8")
                statements = split_statements(sql)
                with connection.transaction():
                    for statement in statements:
                        connection.execute(statement)
                    connection.execute(
                        "INSERT INTO schema_migrations (version) VALUES (%s)",
                        (migration.name,),
                    )
                applied_now.append(migration.name)
                print(f"Applied {migration.name}")
        finally:
            connection.execute(UNLOCK_SQL)

    return applied_now


if __name__ == "__main__":
    migrate()
