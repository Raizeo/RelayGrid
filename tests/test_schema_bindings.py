from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import select

from app.db.models import Event

ORDER = {
    "type": "object",
    "properties": {"id": {"type": "string"}},
    "required": ["id"],
    "additionalProperties": False,
}
GOOD = {"id": "a"}
BAD = {"id": 12345}
WARNING = "X-RelayGrid-Schema-Warning"


@pytest.fixture
def order(client):
    """Schema "order" with an active version 1."""
    register(client)
    activate(client)


def register(client, schema_id="order", document=ORDER):
    response = client.post("/v1/schemas", json={"schema_id": schema_id, "document": document})
    assert response.status_code == 201


def activate(client, version=1, schema_id="order"):
    response = client.post(f"/v1/schemas/{schema_id}/versions/{version}/activate")
    assert response.status_code == 200


def bind(client, mode="enforced", schema_id="order", event_type="order.created"):
    return client.put(
        f"/v1/schemas/bindings/{event_type}",
        json={"schema_id": schema_id, "enforcement_mode": mode},
    )


def deprecate(client, version=1, **body):
    return client.post(f"/v1/schemas/order/versions/{version}/deprecate", json=body)


def send(client, payload=GOOD, key=None, event_type="order.created", **fields):
    return client.post(
        "/v1/events",
        json={"event_type": event_type, "payload": payload, **fields},
        headers={"Idempotency-Key": key} if key else None,
    )


def error_type(response):
    return response.json()["error"]["details"][0]["type"]


def stored_events(database):
    with database() as db:
        return db.scalars(select(Event)).all()


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0


def validations(mode, outcome):
    return sample("relaygrid_schema_validation_total", mode=mode, outcome=outcome)


# Bindings


def test_binding_lifecycle(client, order):
    register(client, "other")
    created = bind(client, "audit_only", "other")
    assert created.status_code == 200
    assert (created.json()["schema_id"], created.json()["enforcement_mode"]) == (
        "other",
        "audit_only",
    )

    changed = bind(client)
    assert changed.json()["schema_id"] == "order"
    assert changed.json()["created_at"] == created.json()["created_at"]
    bind(client, event_type="a.first")

    page = client.get("/v1/schemas/bindings", params={"limit": 1}).json()
    assert (page["total"], page["limit"], page["offset"]) == (2, 1, 0)
    assert [item["event_type"] for item in page["items"]] == ["a.first"]

    assert client.delete("/v1/schemas/bindings/order.created").status_code == 204
    assert client.delete("/v1/schemas/bindings/order.created").status_code == 404
    assert client.get("/v1/schemas/bindings").json()["total"] == 1
    assert send(client, BAD).status_code == 202


def test_binding_covers_event_types_with_slashes_and_spaces(client, order):
    response = bind(client, event_type="%20shop/order%20created%20")

    assert response.json()["event_type"] == "shop/order created"
    assert send(client, BAD, event_type=" shop/order created ").status_code == 422
    assert client.delete("/v1/schemas/bindings/shop/order%20created").status_code == 204


def test_binding_needs_a_usable_schema(client):
    assert error_type(bind(client, schema_id="missing")) == "schema_not_found"
    register(client)
    refused = bind(client)
    assert (refused.status_code, error_type(refused)) == (422, "schema_no_active_version")
    # A draft can be watched before anyone relies on it.
    assert bind(client, "audit_only").status_code == 200


@pytest.mark.parametrize(
    "event_type,body",
    [
        ("order.created", {"schema_id": "order", "enforcement_mode": "strict"}),
        ("order.created", {"schema_id": "order"}),
        ("order.created", {"schema_id": "not valid", "enforcement_mode": "enforced"}),
        ("order.created", {"schema_id": "order", "enforcement_mode": "enforced", "x": 1}),
        ("%20", {"schema_id": "order", "enforcement_mode": "enforced"}),
        ("a%00b", {"schema_id": "order", "enforcement_mode": "enforced"}),
        ("a" * 256, {"schema_id": "order", "enforcement_mode": "enforced"}),
    ],
)
def test_invalid_bindings(client, order, event_type, body):
    response = client.put(f"/v1/schemas/bindings/{event_type}", json=body)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert client.get("/v1/schemas/bindings").json()["total"] == 0


def test_new_endpoints_require_the_api_key(client, monkeypatch):
    monkeypatch.setenv("RELAYGRID_API_KEY", "test-key")

    for response in (
        bind(client),
        client.get("/v1/schemas/bindings"),
        client.delete("/v1/schemas/bindings/order.created"),
        deprecate(client),
    ):
        assert response.status_code == 401
        assert "error" in response.json()


# Enforced


def test_enforced_binding_validates_and_records_the_active_version(client, database, order):
    bind(client)
    accepted, rejected = validations("enforced", "accepted"), validations("enforced", "rejected")

    response = send(client)
    assert response.status_code == 202
    assert (response.json()["schema_id"], response.json()["schema_version"]) == ("order", 1)

    refused = send(client, BAD)
    assert (refused.status_code, error_type(refused)) == (422, "schema.type")
    assert "12345" not in refused.text

    assert len(stored_events(database)) == 1
    assert validations("enforced", "accepted") == accepted + 1
    assert validations("enforced", "rejected") == rejected + 1


def test_enforced_binding_refuses_another_schema(client, database, order):
    register(client, "other")
    activate(client, schema_id="other")
    bind(client)

    refused = send(client, schema_id="other")

    assert (refused.status_code, error_type(refused)) == (422, "schema_binding_mismatch")
    assert stored_events(database) == []
    assert send(client, schema_id="order", schema_version=1).status_code == 202
    assert send(client, BAD, event_type="order.deleted").status_code == 202


# Audit only


def test_audit_only_accepts_and_warns(client, database, order, caplog):
    bind(client, "audit_only")
    before = validations("audit_only", "would_reject")

    response = send(client, BAD)

    assert response.status_code == 202
    assert response.headers[WARNING] == "payload_invalid"
    # The payload did not pass the schema, so the event must not say that it did.
    assert response.json()["schema_id"] is None
    assert validations("audit_only", "would_reject") == before + 1
    assert "12345" not in caplog.text
    assert "12345" not in "".join(str(record.__dict__) for record in caplog.records)

    clean = send(client)
    assert clean.status_code == 202
    assert WARNING not in clean.headers
    assert validations("audit_only", "would_reject") == before + 1
    assert len(stored_events(database)) == 2


def test_audit_only_warns_about_another_schema_and_a_missing_version(client, order):
    register(client, "other")
    bind(client, "audit_only", "other")

    assert send(client, schema_id="order").headers[WARNING] == "schema_binding_mismatch"
    assert send(client).headers[WARNING] == "schema_no_active_version"
    # A schema that the producer names is still checked, as without a binding.
    assert send(client, BAD, schema_id="order").status_code == 422


# Idempotency


def test_retry_of_an_event_accepted_before_the_binding(client, order):
    first = send(client, BAD, key="k-1")
    assert first.status_code == 202
    bind(client)

    retry = send(client, BAD, key="k-1")

    assert (retry.status_code, retry.json()["id"]) == (200, first.json()["id"])
    assert send(client, BAD, key="k-2").status_code == 422


def test_retry_of_an_event_that_got_its_schema_from_the_binding(client, order):
    bind(client)
    first = send(client, key="k-1")
    assert first.json()["schema_id"] == "order"

    # Neither side names a schema, so it is the same request, now and after an unbind.
    assert send(client, key="k-1").status_code == 200
    client.delete("/v1/schemas/bindings/order.created")
    assert send(client, key="k-1").status_code == 200
    assert send(client, {"id": "b"}, key="k-1").status_code == 409


def test_retry_that_drops_a_named_schema_still_conflicts(client, order):
    bind(client)
    assert send(client, key="k-1", schema_id="order").status_code == 202
    assert send(client, key="k-1").status_code == 409


# Deprecation


def test_deprecated_version_is_accepted_with_headers(client, order):
    register(client, document={**ORDER, "required": []})
    activate(client, 2)
    sunset = (datetime.now(timezone.utc) + timedelta(days=30)).replace(microsecond=0)
    offset = sunset.astimezone(timezone(timedelta(hours=5, minutes=30)))
    before = sample("relaygrid_schema_deprecated_uses_total")

    body = deprecate(client, sunset_at=offset.isoformat(), replacement_version=2).json()
    assert body["status"] == "superseded"
    assert body["replacement_version"] == 2
    assert datetime.fromisoformat(body["sunset_at"]).replace(tzinfo=timezone.utc) == sunset

    response = send(client, schema_id="order", schema_version=1)
    assert response.status_code == 202
    deprecated_at = datetime.fromisoformat(body["deprecated_at"]).replace(tzinfo=timezone.utc)
    assert response.headers["Deprecation"] == f"@{int(deprecated_at.timestamp())}"
    assert response.headers["Sunset"].endswith(" GMT")
    assert parsedate_to_datetime(response.headers["Sunset"]) == sunset
    assert (
        response.headers["Link"] == '</v1/schemas/order/versions/2>; rel="successor-version"'
    )
    assert sample("relaygrid_schema_deprecated_uses_total") == before + 1

    current = send(client, schema_id="order")
    assert not {"Deprecation", "Sunset", "Link"} & {name.title() for name in current.headers}
    assert sample("relaygrid_schema_deprecated_uses_total") == before + 1


def test_deprecated_active_version_through_a_binding(client, order):
    bind(client)
    assert client.post("/v1/schemas/order/versions/1/deprecate").status_code == 200

    response = send(client)

    assert response.status_code == 202
    assert response.headers["Deprecation"].startswith("@")
    assert "Sunset" not in response.headers
    assert "Link" not in response.headers
    assert send(client, BAD).status_code == 422


def test_deprecating_again_moves_the_sunset_and_keeps_the_start(client, order):
    first = deprecate(client).json()
    later = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    second = deprecate(client, sunset_at=later).json()

    assert second["deprecated_at"] == first["deprecated_at"]
    assert (first["sunset_at"], second["sunset_at"] is None) == (None, False)
    listed = client.get("/v1/schemas").json()["items"]
    assert listed == [second]


@pytest.mark.parametrize(
    "body",
    [
        {"sunset_at": "2999-01-01T00:00:00"},
        {"sunset_at": "2020-01-01T00:00:00Z"},
        {"replacement_version": 9},
        {"replacement_version": 1},
        {"replacement_version": 0},
        {"note": "x"},
    ],
)
def test_invalid_deprecations(client, order, body):
    response = deprecate(client, **body)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert client.get("/v1/schemas").json()["items"][0]["deprecated_at"] is None


def test_deprecating_an_unknown_version_is_a_404(client, order):
    assert deprecate(client, 2).status_code == 404
