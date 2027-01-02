import pytest
from sqlalchemy import select

from app.db.models import Event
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


def register(client, document=ORDER, schema_id="order"):
    return client.post("/v1/schemas", json={"schema_id": schema_id, "document": document})


def activate(client, version, schema_id="order"):
    return client.post(f"/v1/schemas/{schema_id}/versions/{version}/activate")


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
    assert register(client, changed(required=[])).json()["version"] == 2
    assert register(client, schema_id="other").json()["version"] == 1

    assert activate(client, 1).json()["status"] == "active"
    assert activate(client, 2).json()["status"] == "active"
    assert statuses(client) == [(1, "superseded"), (2, "active")]
    assert activate(client, 1).status_code == 200
    assert statuses(client) == [(1, "active"), (2, "superseded")]
    assert client.get("/v1/schemas").json()["total"] == 3
    assert activate(client, 9).status_code == 404


def test_an_incompatible_version_is_not_stored(client):
    register(client)

    response = register(client, changed(required=["id", "total"]))

    assert response.status_code == 409
    assert "$.total: newly required" in response.json()["error"]["message"]
    assert statuses(client) == [(1, "draft")]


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
    assert client.get("/v1/schemas/order").status_code == 401
    assert client.get("/v1/schemas/order/versions/1").status_code == 401
    assert activate(client, 1).status_code == 401

    headers = {"X-API-Key": "test-key"}
    assert client.get("/v1/schemas", headers=headers).status_code == 200
    assert (
        client.post(
            "/v1/schemas",
            json={"schema_id": "order", "document": ORDER},
            headers=headers,
        ).status_code
        == 201
    )
    assert client.get("/v1/schemas/order", headers=headers).status_code == 404
    assert client.get("/v1/schemas/order/versions/1", headers=headers).status_code == 200


def test_get_active_schema_and_specific_version_lifecycle(client):
    # Unknown schema
    missing = client.get("/v1/schemas/missing")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"

    # Draft only -> no active schema, but version 1 is readable as draft
    v1_doc = ORDER
    assert register(client, v1_doc).status_code == 201
    assert client.get("/v1/schemas/order").status_code == 404
    v1_resp = client.get("/v1/schemas/order/versions/1")
    assert v1_resp.status_code == 200
    assert v1_resp.json()["version"] == 1
    assert v1_resp.json()["status"] == "draft"
    assert v1_resp.json()["document"] == v1_doc

    # Activate v1, register draft v2 -> active remains v1, v2 is draft
    assert activate(client, 1).status_code == 200
    v2_doc = changed(required=[])
    assert register(client, v2_doc).status_code == 201

    active = client.get("/v1/schemas/order")
    assert active.status_code == 200
    assert (active.json()["version"], active.json()["status"]) == (1, "active")
    assert active.json()["document"] == v1_doc

    v2_draft = client.get("/v1/schemas/order/versions/2")
    assert v2_draft.status_code == 200
    assert (v2_draft.json()["version"], v2_draft.json()["status"]) == (2, "draft")

    # Activate v2 over v1 -> active becomes v2, v1 becomes superseded
    assert activate(client, 2).status_code == 200
    active_v2 = client.get("/v1/schemas/order")
    assert active_v2.status_code == 200
    assert (active_v2.json()["version"], active_v2.json()["status"]) == (2, "active")
    assert active_v2.json()["document"] == v2_doc

    v1_superseded = client.get("/v1/schemas/order/versions/1")
    assert v1_superseded.status_code == 200
    assert (v1_superseded.json()["version"], v1_superseded.json()["status"]) == (
        1,
        "superseded",
    )

    # Rollback to v1 -> active becomes v1, v2 becomes superseded
    assert activate(client, 1).status_code == 200
    active_rollback = client.get("/v1/schemas/order")
    assert active_rollback.status_code == 200
    assert (active_rollback.json()["version"], active_rollback.json()["status"]) == (
        1,
        "active",
    )
    v2_superseded = client.get("/v1/schemas/order/versions/2")
    assert v2_superseded.status_code == 200
    assert (v2_superseded.json()["version"], v2_superseded.json()["status"]) == (
        2,
        "superseded",
    )

    # Missing version
    missing_ver = client.get("/v1/schemas/order/versions/99")
    assert missing_ver.status_code == 404
    assert missing_ver.json()["error"]["code"] == "not_found"


@pytest.mark.parametrize(
    "path",
    [
        "/v1/schemas/bad!id",
        "/v1/schemas/bad!id/versions/1",
        "/v1/schemas/order/versions/0",
        "/v1/schemas/order/versions/-1",
        f"/v1/schemas/order/versions/{2**31}",
        "/v1/schemas/order/versions/notanint",
        "/v1/schemas?status=unknown",
    ],
)
def test_schema_read_validation_errors(client, path):
    response = client.get(path)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_list_schemas_status_filter_and_pagination(client):
    # Empty state
    empty = client.get("/v1/schemas", params={"status": "active"}).json()
    assert empty == {"items": [], "total": 0, "limit": 50, "offset": 0}

    # Create multiple schemas across draft, active, and superseded states:
    # order: v1 (superseded), v2 (active), v3 (draft)
    # other: v1 (active), v2 (draft)
    # draft_only: v1 (draft)
    assert register(client, ORDER, schema_id="order").status_code == 201
    v2_order = with_property("note", {"type": "string"})
    assert register(client, v2_order, schema_id="order").status_code == 201
    v3_order = {**v2_order, "required": []}
    assert register(client, v3_order, schema_id="order").status_code == 201
    assert activate(client, 1, schema_id="order").status_code == 200
    assert activate(client, 2, schema_id="order").status_code == 200

    assert register(client, ORDER, schema_id="other").status_code == 201
    assert register(client, changed(required=[]), schema_id="other").status_code == 201
    assert activate(client, 1, schema_id="other").status_code == 200

    assert register(client, ORDER, schema_id="draft_only").status_code == 201

    # Filter by status=active
    active_page = client.get("/v1/schemas", params={"status": "active"}).json()
    assert active_page["total"] == 2
    assert [(item["schema_id"], item["version"], item["status"]) for item in active_page["items"]] == [
        ("order", 2, "active"),
        ("other", 1, "active"),
    ]

    # Filter by status=superseded
    superseded_page = client.get("/v1/schemas", params={"status": "superseded"}).json()
    assert superseded_page["total"] == 1
    assert [(item["schema_id"], item["version"], item["status"]) for item in superseded_page["items"]] == [
        ("order", 1, "superseded"),
    ]

    # Filter by status=draft with pagination (limit=1, offset=1)
    draft_page = client.get(
        "/v1/schemas", params={"status": "draft", "limit": 1, "offset": 1}
    ).json()
    assert draft_page["total"] == 3
    assert draft_page["limit"] == 1
    assert draft_page["offset"] == 1
    assert [(item["schema_id"], item["version"], item["status"]) for item in draft_page["items"]] == [
        ("order", 3, "draft"),
    ]

    # Combine status + schema_id
    order_drafts = client.get(
        "/v1/schemas", params={"schema_id": "order", "status": "draft"}
    ).json()
    assert order_drafts["total"] == 1
    assert [(item["schema_id"], item["version"]) for item in order_drafts["items"]] == [
        ("order", 3)
    ]

    # Rollback order from v2 to v1 and verify status filter reflects it immediately
    assert activate(client, 1, schema_id="order").status_code == 200
    order_active = client.get(
        "/v1/schemas", params={"schema_id": "order", "status": "active"}
    ).json()
    assert order_active["total"] == 1
    assert [(item["version"], item["status"]) for item in order_active["items"]] == [
        (1, "active")
    ]
    order_superseded = client.get(
        "/v1/schemas", params={"schema_id": "order", "status": "superseded"}
    ).json()
    assert order_superseded["total"] == 1
    assert [(item["version"], item["status"]) for item in order_superseded["items"]] == [
        (2, "superseded")
    ]
