from pathlib import Path

import pytest

from app.db.migrate import (
    LEGACY_DUPLICATE_PREFIX_FILES,
    split_statements,
    validate_migration_filenames,
)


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


def test_repo_migrations_have_valid_unique_prefixes():
    repo_migrations = Path(__file__).resolve().parents[1] / "migrations"
    names = validate_migration_filenames(repo_migrations)
    assert "0001_durable_delivery.sql" in names
    assert "0007_event_schema_registry.sql" in names
    for legacy in LEGACY_DUPLICATE_PREFIX_FILES["0005"]:
        assert legacy in names


def test_validate_migration_filenames_accepts_valid_sequential(tmp_path):
    (tmp_path / "README.md").write_text("# Migrations\n", encoding="utf-8")
    (tmp_path / "0001_init.sql").write_text("SELECT 1;\n", encoding="utf-8")
    (tmp_path / "0002_add_index.sql").write_text("SELECT 1;\n", encoding="utf-8")
    assert validate_migration_filenames(tmp_path) == [
        "0001_init.sql",
        "0002_add_index.sql",
    ]


def test_validate_migration_filenames_rejects_new_duplicate_prefix(tmp_path):
    (tmp_path / "0008_first.sql").write_text("SELECT 1;\n", encoding="utf-8")
    (tmp_path / "0008_second.sql").write_text("SELECT 1;\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate migration sequence prefix '0008'"):
        validate_migration_filenames(tmp_path)


def test_validate_migration_filenames_rejects_fourth_0005_file(tmp_path):
    for name in LEGACY_DUPLICATE_PREFIX_FILES["0005"]:
        (tmp_path / name).write_text("SELECT 1;\n", encoding="utf-8")
    (tmp_path / "0005_new_collision.sql").write_text("SELECT 1;\n", encoding="utf-8")
    with pytest.raises(ValueError, match="legacy duplicate prefix '0005'"):
        validate_migration_filenames(tmp_path)


@pytest.mark.parametrize(
    "bad_name",
    ["8_bad.sql", "0008-dashes.sql", "0008_UpperCase.sql", "0008_.sql", "notes.txt"],
)
def test_validate_migration_filenames_rejects_malformed_and_unexpected_files(
    tmp_path, bad_name
):
    (tmp_path / bad_name).write_text("content\n", encoding="utf-8")
    with pytest.raises(ValueError):
        validate_migration_filenames(tmp_path)
