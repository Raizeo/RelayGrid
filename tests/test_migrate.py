import pytest

from app.db.migrate import concurrent_index_name, load_migration, migrate, split_statements, uses_transaction


def test_split_statements_ignores_empty_fragments():
    sql = """
    CREATE TABLE example (id integer PRIMARY KEY);
    ;
      
    INSERT INTO example (id) VALUES (1);
    """
    assert split_statements(sql) == [
        "CREATE TABLE example (id integer PRIMARY KEY)",
        "INSERT INTO example (id) VALUES (1)",
    ]


def test_split_statements_preserves_dollar_quoted_blocks():
    sql = """
    -- Leading comment; should not split
    DO $$
    DECLARE
        msg text := 'semi;colon';
    BEGIN
        RAISE NOTICE '%', msg;
    END
    $$;
    ALTER TABLE example ADD COLUMN ok boolean DEFAULT true;
    """
    statements = split_statements(sql)
    assert len(statements) == 2
    assert statements[0].startswith("-- Leading comment; should not split\n    DO $$")
    assert "RAISE NOTICE '%', msg;" in statements[0]
    assert statements[1] == "ALTER TABLE example ADD COLUMN ok boolean DEFAULT true"


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("CREATE TABLE a (id integer);", True),
        ("-- an ordinary comment about relaygrid: nothing special\nSELECT 1;", True),
        ("-- relaygrid:no-transaction\nDROP INDEX CONCURRENTLY a;", False),
        ("\n  \n  -- relaygrid:no-transaction  \r\nDROP INDEX CONCURRENTLY a;", False),
    ],
)
def test_directive_is_read_from_the_first_line(sql, expected):
    assert uses_transaction(sql) is expected


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("-- relaygrid:no_tx\nSELECT 1;", "unknown directive"),
        ("--relaygrid:no-transaction\nSELECT 1;", "unknown directive"),
        ("-- RelayGrid: no-transaction\nSELECT 1;", "unknown directive"),
        ("-- relaygrid:no-transaction please\nSELECT 1;", "unknown directive"),
        ("-- Adds an index\n-- relaygrid:no-transaction\nSELECT 1;", "must be the first line"),
        ("SELECT 1;\n-- relaygrid:no-transaction", "must be the first line"),
        ("-- relaygrid:no-transaction\n-- relaygrid:no-transaction\n", "must be the first line"),
    ],
)
def test_wrong_directives_are_refused(sql, message):
    with pytest.raises(ValueError, match=message):
        uses_transaction(sql, "0009_index.sql")


def test_a_wrong_directive_stops_the_run_before_any_sql(tmp_path):
    (tmp_path / "0001_fine.sql").write_text("CREATE TABLE a (id integer);", encoding="utf-8")
    (tmp_path / "0002_typo.sql").write_text("-- relaygrid:no_tx\nSELECT 1;", encoding="utf-8")
    # Nothing listens there, so a connection attempt would raise another error.
    with pytest.raises(ValueError, match="0002_typo.sql: unknown directive"):
        migrate(migration_dir=tmp_path, dsn="postgresql://nobody@127.0.0.1:1/none")


@pytest.mark.parametrize(
    ("statement", "name"),
    [
        ("CREATE INDEX CONCURRENTLY ix_a ON events (id)", "ix_a"),
        ("create unique index concurrently if not exists IX_Mixed on events (id)", "ix_mixed"),
        ('CREATE INDEX CONCURRENTLY "IX ""a"".b" ON events (id)', 'IX "a".b'),
        ("CREATE INDEX CONCURRENTLY public.ix_a ON events (id)", "ix_a"),
        ('CREATE INDEX CONCURRENTLY "My.Schema" . "Ix.A" ON events (id)', "Ix.A"),
        ("-- why\nCREATE /* now */ INDEX\n CONCURRENTLY IF NOT EXISTS ix_a -- here\n ON events (id)", "ix_a"),
        ("CREATE INDEX CONCURRENTLY button ON events (id)", "button"),
        ("CREATE INDEX CONCURRENTLY " + "a" * 70 + " ON events (id)", "a" * 63),
        ("CREATE INDEX CONCURRENTLY ON events (id)", None),
        ("CREATE INDEX CONCURRENTLY IF NOT EXISTS ON events (id)", None),
        ("CREATE INDEX ix_a ON events (id)", None),
        ("DROP INDEX CONCURRENTLY ix_a", None),
        ("INSERT INTO notes VALUES ('CREATE INDEX CONCURRENTLY ix_a ON events (id)')", None),
    ],
)
def test_concurrent_index_name(statement, name):
    assert concurrent_index_name(statement) == name


def test_only_concurrent_index_statements_run_without_a_transaction(tmp_path):
    path = tmp_path / "0009_index.sql"
    path.write_text(
        "-- relaygrid:no-transaction\n"
        "-- Replaces the old index\n"
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_new ON events (id);\n"
        'DROP INDEX CONCURRENTLY IF EXISTS public."ix old" CASCADE;\n'
        "-- done\n",
        encoding="utf-8",
    )
    loaded = load_migration(path)
    assert (loaded.version, loaded.transactional, len(loaded.statements)) == (path.name, False, 2)


@pytest.mark.parametrize(
    "statement",
    [
        "DROP TABLE events",
        "CREATE INDEX ix_a ON events (id)",
        "CREATE INDEX CONCURRENTLY ON events (id)",
        "DROP INDEX ix_a",
        "REINDEX INDEX CONCURRENTLY ix_a",
        "UPDATE events SET attempts = 0",
    ],
)
def test_other_statements_need_a_transaction(tmp_path, statement):
    path = tmp_path / "0009_index.sql"
    path.write_text(
        f"-- relaygrid:no-transaction\nDROP INDEX CONCURRENTLY IF EXISTS ix_b;\n{statement};", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="0009_index.sql: statement 2 isn't allowed"):
        load_migration(path)


@pytest.mark.parametrize("value", ["-1", "ten", "1.5", "2147483648", "\u0661"])
def test_migration_timeout_must_be_milliseconds(monkeypatch, value):
    from app.db.migrate import _statement_timeout_ms

    monkeypatch.setenv("DB_MIGRATION_STATEMENT_TIMEOUT_MS", value)
    with pytest.raises(ValueError, match="DB_MIGRATION_STATEMENT_TIMEOUT_MS"):
        _statement_timeout_ms()
