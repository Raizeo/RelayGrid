"""Compare the migrated PostgreSQL contract with the ORM, without changing either."""

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint, inspect, text
from sqlalchemy.dialects import postgresql

from app.db.database import Base
from app.db import models  # noqa: F401 - register all tables before reading metadata

KNOWN_INTENTIONAL_DIFFERENCES = {
    # Only the forward migration runner uses this bookkeeping table.
    "migration_table": "schema_migrations",
    # 0004 leaves the action check unnamed, so PostgreSQL assigns this name.
    "check_names": {("audit_logs", "ck_audit_logs_action"): "audit_logs_action_check"},
    # 0004 uses a JSONB-specific expression. 0007 additionally requires positive
    # schema versions. Require both SQL safeguards even though the ORM omits them.
    "sql_checks": {
        "audit_logs": {"ck_audit_logs_metadata"},
        "event_schema_versions": {"event_schema_versions_version_check"},
    },
    # 0001 and 0005_replay_idempotency omit NULL keys from the indexes.
    # This preserves the ORM's unique semantics for non-null values.
    "predicates": {
        ("events", ("idempotency_key",)): "idempotency_key IS NOT NULL",
        ("events", ("replay_idempotency_key",)): "replay_idempotency_key IS NOT NULL",
    },
}


def column_type(dtype):
    # Compile both sides with the same dialect, including JSONB variants and
    # timezone-aware timestamps. Keep lengths and timezone information intact.
    return dtype.compile(dialect=postgresql.dialect())


def foreign_key(target, columns, ondelete):
    return target, tuple(columns), (ondelete or "NO ACTION").upper()


def orm_snapshot():
    tables = {}
    for table in Base.metadata.sorted_tables:
        name = table.name
        fields = tables[name] = {"primary key": tuple(table.primary_key.columns.keys())}
        for column in table.columns:
            fields[f"column {column.name}"] = (
                column_type(column.type),
                column.nullable,
            )
        for fk in table.foreign_key_constraints:
            fields[f"foreign key {tuple(fk.column_keys)}"] = foreign_key(
                fk.referred_table.name,
                [e.column.name for e in fk.elements],
                fk.ondelete,
            )
        unique = {
            tuple(sorted(c.columns.keys()))
            for c in table.constraints
            if isinstance(c, UniqueConstraint)
        }
        unique.update(
            tuple(sorted(i.columns.keys())) for i in table.indexes if i.unique
        )
        fields["unique keys"] = {
            (cols, KNOWN_INTENTIONAL_DIFFERENCES["predicates"].get((name, cols)))
            for cols in unique
        }
        aliases = KNOWN_INTENTIONAL_DIFFERENCES["check_names"]
        fields["checks"] = {
            aliases.get((name, c.name), c.name)
            for c in table.constraints
            if isinstance(c, CheckConstraint)
        } | KNOWN_INTENTIONAL_DIFFERENCES["sql_checks"].get(name, set())
    return tables


def postgres_snapshot(connection):
    inspector = inspect(connection)
    tables = {}
    for name in inspector.get_table_names():
        if name == KNOWN_INTENTIONAL_DIFFERENCES["migration_table"]:
            continue
        pk = inspector.get_pk_constraint(name)
        fields = tables[name] = {"primary key": tuple(pk["constrained_columns"])}
        for col in inspector.get_columns(name):
            fields[f"column {col['name']}"] = (
                column_type(col["type"]),
                col["nullable"],
            )
        for fk in inspector.get_foreign_keys(name):
            fields[f"foreign key {tuple(fk['constrained_columns'])}"] = foreign_key(
                fk["referred_table"],
                fk["referred_columns"],
                fk["options"].get("ondelete"),
            )
        unique = {
            (tuple(sorted(c["column_names"])), None)
            for c in inspector.get_unique_constraints(name)
        }
        for index in inspector.get_indexes(name):
            if not index["unique"] or index.get("duplicates_constraint"):
                continue
            predicate = index.get("dialect_options", {}).get("postgresql_where")
            if predicate:
                predicate = predicate.removeprefix("(").removesuffix(")")
            unique.add((tuple(sorted(index["column_names"], key=str)), predicate))
        fields["unique keys"] = unique
        fields["checks"] = {c["name"] for c in inspector.get_check_constraints(name)}
    return tables


def differences(expected, actual):
    problems = []
    for table in sorted(expected.keys() | actual.keys()):
        if table not in expected or table not in actual:
            problems.append(
                f"table {table}: expected {table in expected}, actual {table in actual}"
            )
            continue
        left, right = expected[table], actual[table]
        for field in sorted(left.keys() | right.keys()):
            want, got = left.get(field, "<missing>"), right.get(field, "<missing>")
            if want != got:
                problems.append(f"{table}.{field}: expected {want!r}, actual {got!r}")
    return problems


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "extra"])
@pytest.mark.parametrize("field", [None, "column name", "foreign key ('owner',)"])
def test_missing_or_extra_objects(missing, field):
    full = {"widgets": {field: "value"}}
    reduced = {} if field is None else {"widgets": {}}
    errors = differences(full, reduced) if missing else differences(reduced, full)
    assert len(errors) == 1
    assert "widgets" in errors[0] and (field or "table") in errors[0]
    assert "expected" in errors[0] and "actual" in errors[0]


@pytest.mark.parametrize(
    "field, before, after",
    [
        ("column name", ("VARCHAR(24)", False), ("VARCHAR(23)", False)),
        ("column name", ("TEXT", False), ("TEXT", True)),
        (
            "foreign key ('owner',)",
            ("users", ("id",), "CASCADE"),
            ("users", ("id",), "NO ACTION"),
        ),
        ("primary key", ("a", "b"), ("b", "a")),
        ("checks", {"nonnegative"}, set()),
        ("unique keys", {(("name",), "name IS NOT NULL")}, {(("name",), None)}),
    ],
)
def test_changed_fields(field, before, after):
    assert differences({"t": {field: before}}, {"t": {field: after}}) == [
        f"t.{field}: expected {before!r}, actual {after!r}"
    ]


@pytest.mark.postgres
def test_fresh_migrations_match_metadata(postgres):
    with postgres() as session:
        errors = differences(orm_snapshot(), postgres_snapshot(session.connection()))
    assert not errors, "Schema drift (expected ORM, actual PostgreSQL):\n" + "\n".join(
        errors
    )


@pytest.mark.postgres
def test_detects_drift_in_isolated_schema(postgres):
    # The fixture creates a fresh schema. Session close rolls back this DDL.
    with postgres() as session:
        session.execute(
            text("ALTER TABLE events DROP CONSTRAINT ck_events_schema_pair")
        )
        session.execute(
            text("ALTER TABLE events ALTER COLUMN event_type TYPE varchar(40)")
        )
        session.execute(
            text("ALTER TABLE events ALTER COLUMN event_type DROP NOT NULL")
        )
        session.execute(
            text("ALTER TABLE events DROP CONSTRAINT fk_events_schema_version")
        )
        session.execute(text("ALTER TABLE events DROP COLUMN last_error"))
        session.execute(text("DROP INDEX ix_events_idempotency_key"))
        session.execute(text("CREATE TABLE undocumented (id integer)"))
        errors = differences(orm_snapshot(), postgres_snapshot(session.connection()))
    assert any("events.checks" in e and "ck_events_schema_pair" in e for e in errors)
    assert any(
        "events.column event_type" in e and "VARCHAR(40)" in e and "True" in e
        for e in errors
    )
    assert any("table undocumented" in e for e in errors)
    assert any("events.foreign key" in e and "schema_version" in e for e in errors)
    assert any("events.column last_error" in e and "<missing>" in e for e in errors)
    assert any(
        "events.unique keys" in e and "idempotency_key IS NOT NULL" in e for e in errors
    )
