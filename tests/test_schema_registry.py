import pytest
from sqlalchemy import event as sqlalchemy_event, func, select
from sqlalchemy.exc import SQLAlchemyError

from app.db.models import AuditLog, Event, EventSchemaActivation, EventSchemaVersion
from app.schemas import (
    MAX_SCHEMA_BYTES,
    MAX_SCHEMA_DEPTH,
    breaking_changes,
    check_document,
    payload_errors,
)

ORDER = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "total": {"type": "integer"}},
    "required": ["id"],
    "additionalProperties": False,
}


def changed(**values):
    return {**ORDER, **values}


def with_property(name, schema):
    return changed(properties={**ORDER["properties"], name: schema})


def object_with_value(schema):
    return {
        "type": "object",
        "properties": {"value": schema},
        "additionalProperties": False,
    }


@pytest.mark.parametrize(
    "new",
    [
        ORDER,
        changed(required=[]),
        with_property("note", {"type": "string"}),
        with_property("total", {"type": "number"}),
        with_property("total", {}),
        changed(additionalProperties=True),
        changed(title="Order", description="An order"),
    ],
)
def test_compatible_changes(new):
    assert breaking_changes(ORDER, new) == []


@pytest.mark.parametrize(
    "old,new",
    [
        (ORDER, changed(required=["id", "total"])),
        (ORDER, with_property("total", {"type": "string"})),
        (ORDER, with_property("total", {"type": "integer", "minimum": 0})),
        (ORDER, with_property("id", {"type": "string", "enum": ["a"]})),
        (ORDER, changed(properties={"id": {"type": "string"}})),
        (changed(additionalProperties=True), ORDER),
        # An open object already accepted any value under a new name.
        (
            changed(additionalProperties=True),
            {**with_property("note", {"type": "string"}), "additionalProperties": True},
        ),
        ({"enum": [1, 2]}, {"enum": [1]}),
        ({"type": "number"}, {"type": "integer"}),
        ({"maxLength": 5}, {"maxLength": 4}),
        ({"minItems": 1}, {"minItems": 2}),
        (
            {"items": {"type": ["string", "null"]}},
            {"items": {"type": "string"}},
        ),
        (
            {"additionalProperties": {"type": "string"}},
            {"additionalProperties": {"type": "integer"}},
        ),
    ],
)
def test_breaking_changes(old, new):
    assert breaking_changes(old, new)


def nested(depth):
    document = {}
    for _ in range(depth - 1):
        document = {"items": document}
    return document


def test_schema_depth_and_size_limits():
    check_document(nested(MAX_SCHEMA_DEPTH))
    with pytest.raises(ValueError, match="nested deeper"):
        check_document(nested(MAX_SCHEMA_DEPTH + 1))
    with pytest.raises(ValueError, match="nested deeper"):
        check_document(nested(100_000))

    empty = len('{"title":""}')
    check_document({"title": "x" * (MAX_SCHEMA_BYTES - empty)})
    with pytest.raises(ValueError, match="larger than"):
        check_document({"title": "x" * (MAX_SCHEMA_BYTES - empty + 1)})


@pytest.mark.parametrize(
    "document",
    [
        {"type": "nonsense"},
        {"required": "id"},
        {"$ref": "https://example.com/schema.json"},
        {"properties": {"a": {"$ref": "#/$defs/a"}}},
        {"items": {"pattern": "(a+)+$"}},
        {"additionalProperties": {"anyOf": [{}]}},
        {"properties": {"a": True}},
        {"$schema": "http://json-schema.org/draft-07/schema#"},
        {"title": "\x00"},
    ],
)
def test_unsupported_documents_are_refused(document):
    with pytest.raises(ValueError):
        check_document(document)


def test_payload_errors_name_the_place_but_not_the_value():
    errors = payload_errors(ORDER, {"id": 12345, "card-4111": "secret-value"})

    assert {(tuple(error["loc"]), error["type"]) for error in errors} == {
        (("body", "payload", "id"), "schema.type"),
        (("body", "payload"), "schema.additionalProperties"),
    }
    text = str(errors)
    assert not any(value in text for value in ("12345", "4111", "secret-value"))
    assert payload_errors(ORDER, {"id": "a", "total": 3}) == []
    missing = payload_errors({"required": ["a", "b"]}, {})
    assert [error["loc"][-1] for error in missing] == ["a", "b"]
    assert len(payload_errors({"items": {"type": "string"}}, [1] * 100)) == 20


def register(client, document=ORDER, schema_id="order", compatibility_mode=None):
    body = {"schema_id": schema_id, "document": document}
    if compatibility_mode is not None:
        body["compatibility_mode"] = compatibility_mode
    return client.post("/v1/schemas", json=body)


def activate(client, version, schema_id="order"):
    return client.post(f"/v1/schemas/{schema_id}/versions/{version}/activate")


def validate_schema(client, payload, version=None, schema_id="order"):
    return client.post(
        f"/v1/schemas/{schema_id}/validate",
        json={"payload": payload, "version": version},
    )


def send(client, payload=None, headers=None, **fields):
    body = {"event_type": "order.created", "payload": payload or {"id": "a"}, **fields}
    return client.post("/v1/events", json=body, headers=headers)


def statuses(client):
    items = client.get("/v1/schemas", params={"schema_id": "order"}).json()["items"]
    return [(item["version"], item["status"]) for item in items]


def stored_events(database):
    with database() as db:
        return db.scalars(select(Event)).all()


def test_create_list_and_activate(client):
    first = register(client)
    assert first.status_code == 201
    assert (first.json()["version"], first.json()["status"]) == (1, "draft")
    assert first.json()["compatibility_mode"] == "BACKWARD"
    assert register(client, changed(required=[])).json()["version"] == 2
    assert register(client, schema_id="other").json()["version"] == 1

    assert activate(client, 1).json()["status"] == "active"
    assert activate(client, 2).json()["status"] == "active"
    assert statuses(client) == [(1, "superseded"), (2, "active")]
    assert activate(client, 1).status_code == 200
    assert statuses(client) == [(1, "active"), (2, "superseded")]
    assert client.get("/v1/schemas").json()["total"] == 3
    assert activate(client, 9).status_code == 404


def test_schema_mutations_write_allowlisted_audit_records(client, database):
    assert register(client).status_code == 201
    assert activate(client, 1).status_code == 200

    with database() as db:
        records = db.scalars(select(AuditLog).order_by(AuditLog.action)).all()

    assert [(record.action, record.audit_metadata) for record in records] == [
        (
            "schema.version_activated",
            {"schema_id": "order", "version": "1"},
        ),
        (
            "schema.version_created",
            {"schema_id": "order", "version": "1"},
        ),
    ]


def test_schema_creation_and_activation_audits_are_atomic(client, database):
    engine = database.kw["bind"]

    def fail_audit_insert(_conn, _cursor, statement, _params, _context, _many):
        if statement.lstrip().upper().startswith("INSERT INTO AUDIT_LOGS"):
            raise SQLAlchemyError("injected audit insert failure")

    sqlalchemy_event.listen(engine, "before_cursor_execute", fail_audit_insert)
    try:
        response = register(client)
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", fail_audit_insert)

    assert response.status_code == 500
    with database() as db:
        assert db.scalar(select(func.count()).select_from(EventSchemaVersion)) == 0
        assert db.scalar(select(func.count()).select_from(AuditLog)) == 0

    assert register(client).status_code == 201
    sqlalchemy_event.listen(engine, "before_cursor_execute", fail_audit_insert)
    try:
        response = activate(client, 1)
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", fail_audit_insert)

    assert response.status_code == 500
    with database() as db:
        assert db.scalar(select(func.count()).select_from(EventSchemaActivation)) == 0
        assert db.scalar(select(func.count()).select_from(AuditLog)) == 1


def test_dry_run_validates_active_and_draft_without_writes(client, database):
    register(client)
    activate(client, 1)
    register(client, with_property("note", {"type": "string"}))

    with database() as db:
        audit_count = db.scalar(select(func.count()).select_from(AuditLog))

    active = validate_schema(client, {"id": "active"}, version=1)
    draft = validate_schema(client, {"id": "draft", "note": "n"}, version=2)
    default_active = validate_schema(client, {"id": "active"}, version=None)

    assert (active.status_code, active.json()) == (
        200,
        {"schema_id": "order", "version": 1, "valid": True},
    )
    assert (draft.status_code, draft.json()) == (
        200,
        {"schema_id": "order", "version": 2, "valid": True},
    )
    assert default_active.json()["version"] == 1
    assert stored_events(database) == []
    with database() as db:
        assert db.scalar(select(func.count()).select_from(AuditLog)) == audit_count


def test_dry_run_errors_are_sanitized_and_do_not_write_events(client, database):
    register(client)

    response = validate_schema(
        client,
        {"id": 987654321, "card-4111": "private-payload-value"},
        version=1,
    )

    assert response.status_code == 422
    assert response.json()["error"]["details"] == [
        {
            "loc": ["body", "payload", "id"],
            "msg": "Payload violates the schema's 'type' rule",
            "type": "schema.type",
        },
        {
            "loc": ["body", "payload"],
            "msg": "Payload violates the schema's 'additionalProperties' rule",
            "type": "schema.additionalProperties",
        },
    ]
    assert not any(
        secret in response.text
        for secret in ("987654321", "4111", "private-payload-value")
    )
    assert stored_events(database) == []


@pytest.mark.parametrize(
    "change,old,new,backward_compatible",
    [
        pytest.param("add-property", ORDER, with_property("note", {"type": "string"}), True),
        pytest.param(
            "remove-property",
            with_property("note", {"type": "string"}),
            ORDER,
            False,
        ),
        pytest.param(
            "widen-type",
            object_with_value({"type": "integer"}),
            object_with_value({"type": "number"}),
            True,
        ),
        pytest.param(
            "narrow-type",
            object_with_value({"type": "number"}),
            object_with_value({"type": "integer"}),
            False,
        ),
        pytest.param(
            "widen-minimum",
            object_with_value({"type": "integer", "minimum": 1}),
            object_with_value({"type": "integer", "minimum": 0}),
            True,
        ),
        pytest.param(
            "tighten-minimum",
            object_with_value({"type": "integer", "minimum": 0}),
            object_with_value({"type": "integer", "minimum": 1}),
            False,
        ),
        pytest.param(
            "widen-maximum",
            object_with_value({"type": "integer", "maximum": 5}),
            object_with_value({"type": "integer", "maximum": 10}),
            True,
        ),
        pytest.param(
            "tighten-maximum",
            object_with_value({"type": "integer", "maximum": 10}),
            object_with_value({"type": "integer", "maximum": 5}),
            False,
        ),
    ],
)
@pytest.mark.parametrize("mode", ["BACKWARD", "FORWARD", "FULL", "NONE"])
def test_compatibility_directions_cover_schema_changes(
    client, change, old, new, backward_compatible, mode
):
    schema_id = f"compat-{change}-{mode.lower()}"
    register(client, old, schema_id=schema_id)
    activate(client, 1, schema_id=schema_id)

    response = register(
        client, new, schema_id=schema_id, compatibility_mode=mode
    )
    expected_compatible = mode == "NONE" or (
        mode == "BACKWARD" and backward_compatible
    ) or (mode == "FORWARD" and not backward_compatible)

    assert response.status_code == (201 if expected_compatible else 409)


def test_an_incompatible_version_is_not_stored(client, database):
    register(client)
    activate(client, 1)

    response = register(client, changed(required=["id", "total"]))

    assert response.status_code == 409
    assert "$.total: newly required" in response.json()["error"]["message"]
    assert statuses(client) == [(1, "active")]
    with database() as db:
        assert db.scalar(select(func.count()).select_from(EventSchemaVersion)) == 1
        assert db.scalar(select(func.count()).select_from(AuditLog)) == 2


def test_compatibility_is_checked_against_the_active_version(client):
    register(client, {"type": "integer"})
    activate(client, 1)
    assert (
        register(client, {"type": "number"}, compatibility_mode="NONE").status_code
        == 201
    )

    response = register(client, {"type": "integer"})

    assert response.status_code == 201
    assert response.json()["version"] == 3


@pytest.mark.parametrize(
    "mode,status",
    [
        ("BACKWARD", 201),
        ("FORWARD", 409),
        ("FULL", 409),
        ("NONE", 201),
    ],
)
def test_compatibility_modes(client, mode, status):
    schema_id = f"order-{mode.lower()}"
    register(client, {"type": "integer"}, schema_id=schema_id)
    activate(client, 1, schema_id=schema_id)

    response = register(
        client,
        {"type": "number"},
        schema_id=schema_id,
        compatibility_mode=mode,
    )

    assert response.status_code == status
    if status == 201:
        assert response.json()["compatibility_mode"] == mode


def test_invalid_compatibility_mode_is_rejected(client):
    assert register(client, compatibility_mode="UNSAFE").status_code == 422


def test_unsupported_document_is_a_422_that_does_not_echo_it(client):
    response = register(client, {"$ref": "https://internal.example/secret"})

    assert response.status_code == 422
    assert "internal.example" not in response.text


def test_invalid_payload_is_rejected_and_not_stored(client, database):
    register(client)
    activate(client, 1)

    response = send(
        client,
        {"id": 12345},
        headers={"Idempotency-Key": "order-1"},
        schema_id="order",
    )

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["details"] == [
        {
            "loc": ["body", "payload", "id"],
            "msg": "Payload violates the schema's 'type' rule",
            "type": "schema.type",
        }
    ]
    assert "12345" not in response.text
    assert stored_events(database) == []
    # The key was not used up.
    assert send(client, headers={"Idempotency-Key": "order-1"}).status_code == 202


@pytest.mark.parametrize(
    "fields,error_type",
    [
        ({"schema_id": "missing"}, "schema_not_found"),
        ({"schema_id": "order", "schema_version": 9}, "schema_version_not_found"),
        ({"schema_id": "order", "schema_version": 1}, "schema_version_inactive"),
        ({"schema_id": "order"}, "schema_no_active_version"),
        ({"schema_version": 1}, "schema_id_required"),
    ],
)
def test_unusable_schema_references(client, database, fields, error_type):
    register(client)

    response = send(client, **fields)

    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["type"] == error_type
    assert stored_events(database) == []


def test_event_without_a_schema_is_not_validated(client):
    register(client)
    activate(client, 1)

    response = send(client, {"anything": 1})

    assert response.status_code == 202
    assert response.json()["schema_id"] is None
    assert response.json()["schema_version"] is None


def test_history_keeps_the_version_used_at_acceptance(client):
    register(client)
    activate(client, 1)
    first = send(client, schema_id="order").json()
    assert first["schema_version"] == 1

    register(client, with_property("note", {"type": "string"}))
    activate(client, 2)
    second = send(client, {"id": "b", "note": "n"}, schema_id="order").json()
    assert second["schema_version"] == 2
    # A producer that pins the earlier version keeps it after the switch.
    pinned = send(client, schema_id="order", schema_version=1)
    assert pinned.json()["schema_version"] == 1
    assert send(
        client, {"id": "b", "note": "n"}, schema_id="order", schema_version=1
    ).status_code == 422

    url = f"/v1/events/{first['id']}"
    assert client.get(url).json()["schema_version"] == 1
    assert client.post(f"{url}/replay").json()["schema_version"] == 1
    listed = client.get("/v1/events").json()["items"]
    assert sorted(item["schema_version"] for item in listed) == [1, 1, 1, 2]


def test_idempotent_retry_keeps_the_accepted_version(client):
    register(client)
    activate(client, 1)
    key = {"Idempotency-Key": "order-1"}
    first = send(client, headers=key, schema_id="order").json()
    register(client, changed(required=[]))
    activate(client, 2)

    retry = send(client, headers=key, schema_id="order")

    assert retry.status_code == 200
    assert (retry.json()["id"], retry.json()["schema_version"]) == (first["id"], 1)
    assert send(client, headers=key, schema_id="order", schema_version=2).status_code == 409
    assert send(client, headers=key).status_code == 409


def test_schema_endpoints_require_the_api_key(client, monkeypatch):
    monkeypatch.setenv("RELAYGRID_API_KEY", "test-key")

    assert register(client).status_code == 401
    assert client.get("/v1/schemas").status_code == 401
    assert activate(client, 1).status_code == 401
    assert (
        client.get("/v1/schemas", headers={"X-API-Key": "test-key"}).status_code == 200
    )
