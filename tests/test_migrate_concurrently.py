"""Migrations without a transaction, which build indexes while the tables stay writable."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg
import pytest
from sqlalchemy.engine import make_url

from app.db import migrate as migrations
from app.db.migrate import MigrationError, find_invalid_indexes

pytestmark = pytest.mark.postgres

HEADER = "-- relaygrid:no-transaction\n"
INDEX = HEADER + "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ix_probe ON probe (n);"


@pytest.fixture
def connection(postgres_url):
    dsn = make_url(postgres_url).set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("CREATE TABLE probe (n integer)")
        yield connection


@pytest.fixture
def run(connection, migrate, tmp_path):
    """Writes the files and applies them, next to any file of an earlier call."""

    def run(**files):
        for name, sql in files.items():
            (tmp_path / f"{name}.sql").write_text(sql, encoding="utf-8")
        return migrate(migration_dir=tmp_path)

    return run


def recorded(connection):
    return [row[0] for row in connection.execute("SELECT version FROM schema_migrations ORDER BY version")]


def is_valid(connection, name):
    row = connection.execute(
        "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(quote_ident(%s))", (name,)
    ).fetchone()
    return row and row[0]


def test_index_is_built_and_recorded_once(connection, run):
    assert run(m1=INDEX) == ["m1.sql"]
    assert is_valid(connection, "ix_probe") is True
    assert recorded(connection) == ["m1.sql"]
    assert run() == []


def test_interrupted_build_heals_on_the_next_run(connection, run):
    connection.execute("INSERT INTO probe VALUES (1), (1)")
    files = {
        "m1": "CREATE TABLE before_it (id integer);",
        "m2": HEADER + "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_first ON probe (n);\n" + INDEX[len(HEADER) :],
    }
    with pytest.raises(MigrationError, match=r"m2.sql: statement 2 of 2 \(index ix_probe\) failed") as failure:
        run(**files)
    assert isinstance(failure.value.__cause__, psycopg.errors.UniqueViolation)
    assert find_invalid_indexes(connection) == ["ix_probe"]
    assert recorded(connection) == ["m1.sql"]

    # Without the cleanup, IF NOT EXISTS would accept the invalid index.
    connection.execute("DELETE FROM probe WHERE ctid = (SELECT min(ctid) FROM probe)")
    assert run() == ["m2.sql"]
    assert find_invalid_indexes(connection) == []
    assert is_valid(connection, "ix_probe") is True
    assert is_valid(connection, "ix_first") is True
    assert recorded(connection) == ["m1.sql", "m2.sql"]


def test_invalid_index_with_a_quoted_name_is_rebuilt(connection, run):
    name = 'Ix "odd".name'
    quoted = '"' + name.replace('"', '""') + '"'
    connection.execute("INSERT INTO probe VALUES (1), (1)")
    with pytest.raises(psycopg.errors.UniqueViolation):
        connection.execute(f"CREATE UNIQUE INDEX CONCURRENTLY {quoted} ON probe (n)")
    assert find_invalid_indexes(connection) == [name]
    assert run(m1=f"{HEADER}CREATE INDEX CONCURRENTLY IF NOT EXISTS {quoted} ON probe (n);") == ["m1.sql"]
    assert is_valid(connection, name) is True


def test_only_the_named_invalid_index_is_dropped(connection, run):
    connection.execute("INSERT INTO probe VALUES (1), (1)")
    with pytest.raises(psycopg.errors.UniqueViolation):
        connection.execute("CREATE UNIQUE INDEX CONCURRENTLY ix_other ON probe (n)")
    run(m1=HEADER + "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_probe ON probe (n);")
    assert find_invalid_indexes(connection) == ["ix_other"]
    run(m2=HEADER + "DROP INDEX CONCURRENTLY IF EXISTS ix_other;")
    assert find_invalid_indexes(connection) == []


def test_invalid_indexes_of_other_schemas_are_left_alone(connection, run):
    schema = connection.execute("SELECT current_schema()").fetchone()[0]
    other = schema + "_x"
    connection.execute(f"CREATE SCHEMA {other}")
    try:
        connection.execute(f"CREATE TABLE {other}.probe AS SELECT 1 AS n FROM generate_series(1, 2)")
        with pytest.raises(psycopg.errors.UniqueViolation):
            connection.execute(f"CREATE UNIQUE INDEX CONCURRENTLY ix_probe ON {other}.probe (n)")
        assert find_invalid_indexes(connection) == []
        run(m1=INDEX)
        connection.execute(f"SET search_path = {other}")
        assert find_invalid_indexes(connection) == ["ix_probe"]

        # An index that ends up in another schema isn't the one that was checked.
        elsewhere = f"{HEADER}CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_elsewhere ON {other}.probe (n);"
        with pytest.raises(MigrationError, match="left no valid index ix_elsewhere"):
            run(m2=elsewhere)
    finally:
        connection.execute(f"SET search_path = {schema}")
        connection.execute(f"DROP SCHEMA {other} CASCADE")
    assert recorded(connection) == ["m1.sql"]


def test_an_ordinary_migration_still_rolls_back(connection, run):
    with pytest.raises(psycopg.errors.DivisionByZero):
        run(m1=INDEX, m2="CREATE TABLE half_done (id integer); SELECT 1 / 0;")
    assert recorded(connection) == ["m1.sql"]
    assert connection.execute("SELECT to_regclass('half_done')").fetchone() == (None,)


def test_runners_that_wait_do_not_block_the_build(connection, migrate, tmp_path):
    """With a blocking lock query, the build would wait for the waiting runners and they for the build."""
    connection.execute("INSERT INTO probe SELECT generate_series(1, 50000)")
    (tmp_path / "m1.sql").write_text(INDEX, encoding="utf-8")
    start = Barrier(4)

    def run(_):
        start.wait(10)
        return migrate(migration_dir=tmp_path)

    with ThreadPoolExecutor(4) as pool:
        results = sorted(pool.map(run, range(4)))
    assert results == [[], [], [], ["m1.sql"]]
    assert is_valid(connection, "ix_probe") is True


def test_migration_timeout_applies_and_is_restored(connection, run, monkeypatch):
    seen = []
    real = migrations._index_is_valid

    def spy(connection, name):
        seen.append(connection.execute("SHOW statement_timeout").fetchone()[0])
        return real(connection, name)

    monkeypatch.setattr(migrations, "_index_is_valid", spy)
    monkeypatch.setenv("DB_MIGRATION_STATEMENT_TIMEOUT_MS", "90000")
    check = "DO $$ BEGIN ASSERT current_setting('statement_timeout') = '{}'; END $$;"
    run(
        m1="SET statement_timeout = '7s';",
        m2=INDEX,
        m3=check.format("7s"),
    )
    assert seen == ["90s"]
    monkeypatch.delenv("DB_MIGRATION_STATEMENT_TIMEOUT_MS")
    run(m4=HEADER + "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_default ON probe (n);")
    assert seen == ["90s", "0"]
