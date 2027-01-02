import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg import sql as pg_sql
from sqlalchemy.engine import make_url

from app.db.database import DATABASE_URL

MIGRATIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version varchar(255) PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""
LOCK_SQL = "SELECT pg_try_advisory_lock(hashtext('relaygrid.migrations:' || current_schema()))"
UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext('relaygrid.migrations:' || current_schema()))"
LOCK_RETRY_SECONDS = 0.2

NO_TRANSACTION = "-- relaygrid:no-transaction"
_DIRECTIVE = re.compile(r"\s*--\s*relaygrid\s*:", re.IGNORECASE)

# Space between two SQL words, which may hold comments.
_GAP = r"(?:\s|--[^\n]*(?:\n|$)|/\*.*?\*/)"
_IDENTIFIER = r'(?:"(?:[^"]|"")+"|[^\W\d][\w$]*)'
_NAME = rf"{_IDENTIFIER}(?:{_GAP}*\.{_GAP}*{_IDENTIFIER})?"
_ONLY_COMMENTS = re.compile(rf"{_GAP}*", re.DOTALL)
_CREATE_INDEX = re.compile(
    rf"{_GAP}*CREATE{_GAP}+(?:UNIQUE{_GAP}+)?INDEX{_GAP}+CONCURRENTLY{_GAP}+"
    rf"(?:IF{_GAP}+NOT{_GAP}+EXISTS{_GAP}+)?(?P<name>{_NAME}){_GAP}+ON\b",
    re.IGNORECASE | re.DOTALL,
)
_DROP_INDEX = re.compile(
    rf"{_GAP}*DROP{_GAP}+INDEX{_GAP}+CONCURRENTLY{_GAP}+"
    rf"(?:IF{_GAP}+EXISTS{_GAP}+)?(?P<name>{_NAME})(?:{_GAP}+(?:RESTRICT|CASCADE))?{_GAP}*",
    re.IGNORECASE | re.DOTALL,
)


class MigrationError(RuntimeError):
    """A migration without a transaction stopped. It isn't recorded, so the next run tries it again."""


@dataclass(frozen=True)
class Migration:
    version: str
    statements: list[str]
    transactional: bool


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


def uses_transaction(sql: str, source: str = "migration") -> bool:
    """Read the header directive. Anything that only looks like it is an error and never ignored."""
    transactional = True
    lines = [line for line in sql.splitlines() if line.strip()]
    for position, line in enumerate(lines):
        if not _DIRECTIVE.match(line):
            continue
        if line.strip() != NO_TRANSACTION:
            raise ValueError(f"{source}: unknown directive {line.strip()!r}, only {NO_TRANSACTION!r} exists")
        if position:
            raise ValueError(f"{source}: {NO_TRANSACTION!r} must be the first line")
        transactional = False
    return transactional


def _unquote(identifier: str) -> str:
    """The name as PostgreSQL stores it: folded to lower case unless quoted, and at most 63 bytes."""
    if identifier.startswith('"'):
        name = identifier[1:-1].replace('""', '"')
    else:
        name = identifier.lower()
    return name.encode()[:63].decode(errors="ignore")


def concurrent_index_name(statement: str) -> str | None:
    """Name of the index that ``CREATE INDEX CONCURRENTLY`` builds, without its schema, or None."""
    match = _CREATE_INDEX.match(statement)
    return _unquote(re.findall(_IDENTIFIER, _without_comments(match["name"]))[-1]) if match else None


def _without_comments(name: str) -> str:
    return re.sub(r'("(?:[^"]|"")+")|--[^\n]*(?:\n|$)|/\*.*?\*/', lambda m: m[1] or " ", name, flags=re.DOTALL)


def load_migration(path: Path) -> Migration:
    """Read one file, and refuse what couldn't be repeated safely without a transaction."""
    sql = path.read_text(encoding="utf-8")
    transactional = uses_transaction(sql, path.name)
    statements = split_statements(sql)
    if not transactional:
        statements = [statement for statement in statements if not _ONLY_COMMENTS.fullmatch(statement)]
        for number, statement in enumerate(statements, 1):
            if concurrent_index_name(statement) is None and not _DROP_INDEX.fullmatch(statement):
                raise ValueError(
                    f"{path.name}: statement {number} isn't allowed without a transaction. Use only "
                    "CREATE INDEX CONCURRENTLY with an index name and DROP INDEX CONCURRENTLY, "
                    "and put everything else in a migration of its own"
                )
    return Migration(path.name, statements, transactional)


def _statement_timeout_ms() -> int | None:
    """Limit for each statement without a transaction. Unset keeps the one of the connection, 0 means none."""
    raw = os.getenv("DB_MIGRATION_STATEMENT_TIMEOUT_MS", "").strip()
    if not raw:
        return None
    # PostgreSQL stores the timeout in 32 bits.
    if not raw.isascii() or not raw.isdigit() or int(raw) > 2_147_483_647:
        raise ValueError("DB_MIGRATION_STATEMENT_TIMEOUT_MS must be a whole number of milliseconds, 0 or more")
    return int(raw)


def find_invalid_indexes(connection: psycopg.Connection) -> list[str]:
    """Indexes in the current schema that an interrupted concurrent build left behind. Changes nothing."""
    rows = connection.execute(
        "SELECT c.relname FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() AND NOT i.indisvalid "
        "ORDER BY c.relname"
    ).fetchall()
    return [row[0] for row in rows]


def _index_is_valid(connection: psycopg.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT i.indisvalid FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() AND c.relname = %s",
        (name,),
    ).fetchone()
    return bool(row and row[0])


def _run_without_transaction(connection: psycopg.Connection, migration: Migration) -> None:
    """Run each statement on its own. A repeated run first drops what a failed index build left."""
    timeout = _statement_timeout_ms()
    row = connection.execute("SELECT current_schema(), current_setting('statement_timeout')").fetchone()
    schema, previous_timeout = row
    try:
        if timeout is not None:
            connection.execute("SELECT set_config('statement_timeout', %s, false)", (str(timeout),))
        for number, statement in enumerate(migration.statements, 1):
            index = concurrent_index_name(statement)
            try:
                if index is not None and index in find_invalid_indexes(connection):
                    connection.execute(
                        pg_sql.SQL("DROP INDEX CONCURRENTLY IF EXISTS {}").format(pg_sql.Identifier(schema, index))
                    )
                connection.execute(statement)
            except psycopg.Error as error:
                target = f" (index {index})" if index else ""
                raise MigrationError(
                    f"{migration.version}: statement {number} of {len(migration.statements)}{target} failed: {error}"
                ) from error
            if index is not None and not _index_is_valid(connection, index):
                raise MigrationError(
                    f"{migration.version}: statement {number} of {len(migration.statements)} "
                    f"left no valid index {index} in schema {schema}"
                )
    finally:
        if timeout is not None and not connection.closed:
            connection.execute("SELECT set_config('statement_timeout', %s, false)", (previous_timeout,))


def _acquire_lock(connection: psycopg.Connection) -> None:
    """Wait for the other runners, but ask again and again instead of waiting inside one query.

    A waiting query holds a snapshot, and a concurrent index build waits for every older snapshot.
    With ``pg_advisory_lock`` the runner that builds and the one that waits would block each other.
    """
    while not connection.execute(LOCK_SQL).fetchone()[0]:
        time.sleep(LOCK_RETRY_SECONDS)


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


def _record(connection: psycopg.Connection, migration: Migration) -> None:
    connection.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (migration.version,))


def migrate(migration_dir: Path | None = None, dsn: str | None = None) -> list[str]:
    """Apply unrecorded SQL migrations serially and return the newly applied versions."""
    target_dsn = dsn or make_url(DATABASE_URL).set(drivername="postgresql").render_as_string(hide_password=False)
    directory = migration_dir or Path(__file__).resolve().parents[2] / "migrations"
    # All files are read first, so a wrong directive stops the run before any SQL.
    migrations = [load_migration(path) for path in sorted(directory.glob("*.sql"))]
    available_names = [migration.version for migration in migrations]
    applied_now: list[str] = []

    with psycopg.connect(target_dsn, autocommit=True) as connection:
        _acquire_lock(connection)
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
                if migration.version in recorded:
                    continue
                if migration.transactional:
                    with connection.transaction():
                        for statement in migration.statements:
                            connection.execute(statement)
                        _record(connection, migration)
                else:
                    _run_without_transaction(connection, migration)
                    _record(connection, migration)
                applied_now.append(migration.version)
                print(f"Applied {migration.version}")
        finally:
            connection.execute(UNLOCK_SQL)

    return applied_now


if __name__ == "__main__":
    migrate()
