import re
from pathlib import Path

import psycopg
from sqlalchemy.engine import make_url

from app.db.database import DATABASE_URL

MIGRATION_FILENAME_PATTERN = re.compile(r"^([0-9]{4})_[a-z0-9_]+\.sql$")
ALLOWED_NON_SQL_FILES = frozenset({"README.md"})
LEGACY_DUPLICATE_PREFIX_FILES: dict[str, frozenset[str]] = {
    "0005": frozenset(
        {
            "0005_payload_digest.sql",
            "0005_replay_idempotency.sql",
            "0005_timestamp_invariants.sql",
        }
    ),
}

MIGRATIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version varchar(255) PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""
LOCK_SQL = "SELECT pg_advisory_lock(hashtext('relaygrid.migrations:' || current_schema()))"
UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext('relaygrid.migrations:' || current_schema()))"


def validate_migration_filenames(migration_dir: Path) -> list[str]:
    """Validate migration naming rules and forbid new duplicate 4-digit prefixes.

    Returns the sorted list of validated migration filenames, or raises
    ``ValueError`` with an actionable message.
    """
    entries = sorted(p for p in migration_dir.iterdir() if p.is_file())
    sql_names: list[str] = []
    by_prefix: dict[str, list[str]] = {}

    for entry in entries:
        if entry.suffix != ".sql":
            if entry.name in ALLOWED_NON_SQL_FILES:
                continue
            raise ValueError(
                f"Unexpected non-SQL file in migrations directory: {entry.name!r} "
                f"(allowed: {sorted(ALLOWED_NON_SQL_FILES)})"
            )
        match = MIGRATION_FILENAME_PATTERN.fullmatch(entry.name)
        if match is None:
            raise ValueError(
                f"Invalid migration filename {entry.name!r}; expected "
                f"{MIGRATION_FILENAME_PATTERN.pattern}"
            )
        prefix = match.group(1)
        by_prefix.setdefault(prefix, []).append(entry.name)
        sql_names.append(entry.name)

    for prefix, names in sorted(by_prefix.items()):
        if len(names) <= 1:
            continue
        allowed = LEGACY_DUPLICATE_PREFIX_FILES.get(prefix)
        if allowed is None:
            raise ValueError(
                f"Duplicate migration sequence prefix {prefix!r}: {names}. "
                "Assign a unique 4-digit prefix."
            )
        extra = [name for name in names if name not in allowed]
        if extra:
            raise ValueError(
                f"Unexpected file(s) using legacy duplicate prefix {prefix!r}: {extra}. "
                "Do not add new migrations under a grandfathered prefix."
            )

    return sql_names


def _dollar_tag(sql: str, pos: int) -> str | None:
    """Return a PostgreSQL dollar-quoting tag starting at ``pos``, or None."""
    if sql[pos] != "$":
        return None
    end = sql.find("$", pos + 1)
    if end == -1:
        return None
    tag_body = sql[pos + 1 : end]
    if tag_body == "" or (tag_body[0].isalpha() or tag_body[0] == "_") and all(
        ch.isalnum() or ch == "_" for ch in tag_body
    ):
        return sql[pos : end + 1]
    return None


def split_statements(sql: str) -> list[str]:
    """Split a SQL migration file into non-empty statements, respecting quotes and $$ blocks."""
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    length = len(sql)
    in_single_quote = False
    in_line_comment = False
    in_block_comment = False
    dollar_tag: str | None = None

    while i < length:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < length else ""

        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment:
            buf.append(ch)
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue

        if dollar_tag is not None:
            if sql.startswith(dollar_tag, i):
                buf.append(dollar_tag)
                i += len(dollar_tag)
                dollar_tag = None
            else:
                buf.append(ch)
                i += 1
            continue

        if in_single_quote:
            buf.append(ch)
            if ch == "'":
                if nxt == "'":
                    buf.append(nxt)
                    i += 2
                else:
                    in_single_quote = False
                    i += 1
            else:
                i += 1
            continue

        if ch == "-" and nxt == "-":
            buf.append("--")
            in_line_comment = True
            i += 2
        elif ch == "/" and nxt == "*":
            buf.append("/*")
            in_block_comment = True
            i += 2
        elif ch == "'":
            buf.append(ch)
            in_single_quote = True
            i += 1
        elif ch == "$":
            tag = _dollar_tag(sql, i)
            if tag is not None:
                buf.append(tag)
                dollar_tag = tag
                i += len(tag)
            else:
                buf.append(ch)
                i += 1
        elif ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf.clear()
            i += 1
        else:
            buf.append(ch)
            i += 1

    trailing = "".join(buf).strip()
    if trailing:
        statements.append(trailing)
    return statements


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


def _constraint_exists(connection: psycopg.Connection, table_name: str, constraint_name: str) -> bool:
    row = connection.execute(
        "SELECT EXISTS ("
        "  SELECT 1 FROM information_schema.table_constraints "
        "  WHERE table_schema = current_schema() AND table_name = %s AND constraint_name = %s"
        ")",
        (table_name, constraint_name),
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
            _column_exists(connection, "events", "replay_idempotency_key")
            and _column_exists(connection, "events", "replay_source_id")
            and "0005_replay_idempotency.sql" in available
        ):
            adopted.add("0005_replay_idempotency.sql")

        if (
            _column_exists(connection, "events", "error_code")
            and _column_exists(connection, "delivery_attempts", "error_code")
            and "0003_delivery_error_codes.sql" in available
        ):
            adopted.add("0003_delivery_error_codes.sql")

        if _column_exists(connection, "events", "payload_sha256") and "0005_payload_digest.sql" in available:
            adopted.add("0005_payload_digest.sql")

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
    if (
        has_0001
        and _constraint_exists(connection, "events", "ck_events_timestamp_invariants")
        and _constraint_exists(connection, "delivery_attempts", "ck_delivery_attempts_timestamp_invariants")
        and "0005_timestamp_invariants.sql" in available
    ):
        adopted.add("0005_timestamp_invariants.sql")

    if (
        has_0001
        and _table_exists(connection, "event_schema_versions")
        and _table_exists(connection, "event_schema_activations")
        and _column_exists(connection, "events", "schema_version")
        and "0007_event_schema_registry.sql" in available
    ):
        adopted.add("0007_event_schema_registry.sql")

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
