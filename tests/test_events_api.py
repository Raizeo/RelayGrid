from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request

from app.receiver import main as receiver
from app.db.models import Event
from app.worker import main as worker


@pytest.mark.parametrize("request_id", ["a", "Z9._:-" + "a" * 58])
def test_health_preserves_valid_request_id(client, request_id):
    response = client.get("/health", headers={"X-Request-ID": request_id})

    assert response.status_code == 200
    assert response.headers.get_list("X-Request-ID") == [request_id]


@pytest.mark.parametrize("request_id", [None, "", "bad id", "a" * 65])
def test_health_generates_missing_or_invalid_request_id(client, request_id):
    headers = {} if request_id is None else {"X-Request-ID": request_id}
    response = client.get("/health", headers=headers)

    assert response.status_code == 200
    generated = response.headers["X-Request-ID"]
    assert generated != request_id
    assert UUID(generated).version == 4


def request(request_id=None):
    headers = [] if request_id is None else [(b"x-request-id", request_id.encode())]
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/events",
            "raw_path": b"/v1/events",
            "query_string": b"",
            "headers": headers,
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1234),
        }
    )


def test_event_ingestion_lists_details_and_attempt_history(database):
    with database() as db:
        response = Response()
        event = receiver.create_event(
            receiver.EventCreate(event_type=" payment.succeeded ", payload={"id": "pay_1"}),
            request("request-123"),
            response,
            idempotency_key=None,
            db=db,
            _=None,
        )
        route = next(route for route in receiver.app.routes if route.path == "/v1/events" and "POST" in route.methods)
        assert route.status_code == 202
        assert event.event_type == "payment.succeeded"
        assert event.status == "pending"
        assert UUID(str(event.id))
        assert response.headers["x-request-id"] == "request-123"

        page = receiver.list_events(limit=10, offset=0, status="pending", event_type=None, db=db, _=None)
        assert page.total == 1
        assert page.items[0].id == event.id
        detail = receiver.get_event(event.id, db=db, _=None)
        assert detail.payload == {"id": "pay_1"}
        assert receiver.list_attempts(event.id, db=db, _=None) == []


def test_error_codes_are_exposed_in_event_and_attempt_api_responses(client, monkeypatch):
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    created = client.post("/v1/events", json={"event_type": "order.created", "payload": {"id": "ord_1"}})
    assert created.status_code == 202
    assert created.json()["error_code"] is None

    claimed = worker.claim_events()
    transport = httpx.MockTransport(lambda _request: httpx.Response(503))
    with httpx.Client(transport=transport) as delivery_client:
        worker.deliver_event(*claimed[0], client=delivery_client)

    event_id = created.json()["id"]
    event_response = client.get(f"/v1/events/{event_id}")
    attempts_response = client.get(f"/v1/events/{event_id}/attempts")
    assert event_response.status_code == 200
    assert event_response.json()["error_code"] == "http_5xx_server"
    assert attempts_response.status_code == 200
    assert attempts_response.json()[0]["error_code"] == "http_5xx_server"
    console_attempts = client.get("/v1/attempts")
    assert console_attempts.status_code == 200
    assert console_attempts.json()["items"][0]["error_code"] == "http_5xx_server"


def test_ordering_key_validation_inspection_and_explicit_failed_head_release(client, monkeypatch):
    invalid = client.post(
        "/v1/events",
        json={"event_type": "account.updated", "payload": {}, "ordering_key": "bad key"},
    )
    assert invalid.status_code == 422

    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    first = client.post(
        "/v1/events",
        json={"event_type": "account.updated", "payload": {"id": "a1"}, "ordering_key": "account.a1"},
    )
    second = client.post(
        "/v1/events",
        json={"event_type": "account.deleted", "payload": {"id": "a1"}, "ordering_key": "account.a1"},
    )
    first_id = UUID(first.json()["id"])
    assert first.status_code == second.status_code == 202
    assert first.json()["ordering_key"] == "account.a1"

    claim = worker.claim_events()
    assert [event_id for event_id, _ in claim] == [first_id]
    transport = httpx.MockTransport(lambda _request: httpx.Response(400))
    with httpx.Client(transport=transport) as delivery_client:
        worker.deliver_event(*claim[0], client=delivery_client)

    attempts = client.get(f"/v1/events/{first_id}/attempts")
    assert attempts.json()[0]["ordering_key"] == "account.a1"
    assert worker.claim_events() == []

    released = client.post(f"/v1/events/{first_id}/ordering/release")
    assert released.status_code == 200
    assert released.json()["ordering_key"] == "account.a1"
    assert released.json()["policy"] == "later_deliveries_may_proceed"
    assert "payload" not in released.json()
    assert [event_id for event_id, _ in worker.claim_events()] == [UUID(second.json()["id"])]

    audit = client.get(
        "/v1/audit-logs",
        params={"action": "ordering.predecessor_released", "resource_id": str(first_id)},
    )
    assert audit.status_code == 200
    assert audit.json()["total"] == 1


def test_idempotency_key_returns_existing_event(database):
    body = receiver.EventCreate(event_type="order.created", payload={"id": "ord_1", "amount": 100})
    reordered = receiver.EventCreate(event_type=" order.created ", payload={"amount": 100, "id": "ord_1"})
    with database() as db:
        first_response = Response()
        first = receiver.create_event(body, request(), first_response, "order-1", db, None)
        repeated_response = Response()
        repeated = receiver.create_event(reordered, request(), repeated_response, "order-1", db, None)
        route = next(route for route in receiver.app.routes if route.path == "/v1/events" and "POST" in route.methods)
        assert route.status_code == 202
        assert repeated_response.status_code == 200
        assert repeated.id == first.id
        assert receiver.list_events(limit=50, offset=0, status=None, event_type=None, db=db, _=None).total == 1


def test_idempotency_key_conflict_returns_409_without_leaking_payload(client):
    first = client.post(
        "/v1/events",
        headers={"Idempotency-Key": "order-conflict-1", "X-Request-ID": "req-first"},
        json={"event_type": "order.created", "payload": {"secret": "original_secret", "flag": True}},
    )
    assert first.status_code == 202
    original_id = first.json()["id"]

    # Key order difference is equivalent and returns 200 with original ID.
    same = client.post(
        "/v1/events",
        headers={"Idempotency-Key": "order-conflict-1"},
        json={"event_type": "order.created", "payload": {"flag": True, "secret": "original_secret"}},
    )
    assert same.status_code == 200
    assert same.json()["id"] == original_id

    for bad_body in (
        {"event_type": "order.updated", "payload": {"secret": "original_secret", "flag": True}},
        {"event_type": "order.created", "payload": {"secret": "different_secret", "flag": True}},
        {"event_type": "order.created", "payload": {"secret": "original_secret", "flag": 1}},
    ):
        conflict = client.post(
            "/v1/events",
            headers={"Idempotency-Key": "order-conflict-1", "X-Request-ID": "req-conflict"},
            json=bad_body,
        )
        assert conflict.status_code == 409
        assert conflict.headers["X-Request-ID"] == "req-conflict"
        assert "original_secret" not in conflict.text
        assert "different_secret" not in conflict.text

    listed = client.get("/v1/events")
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == original_id
    assert listed.json()["items"][0]["payload"] == {"secret": "original_secret", "flag": True}


def test_idempotency_conflict_on_integrity_error_race(database, monkeypatch):
    original_body = receiver.EventCreate(event_type="order.created", payload={"id": "ord_1"})
    conflicting_body = receiver.EventCreate(event_type="order.created", payload={"id": "ord_2"})
    with database() as db:
        first = receiver.create_event(original_body, request(), Response(), "race-key", db, None)

        real_scalar = db.scalar
        first_lookup_skipped = {"done": False}

        def simulate_race(stmt, *args, **kwargs):
            if not first_lookup_skipped["done"]:
                first_lookup_skipped["done"] = True
                return None
            return real_scalar(stmt, *args, **kwargs)

        monkeypatch.setattr(db, "scalar", simulate_race)
        with pytest.raises(HTTPException) as exc:
            receiver.create_event(conflicting_body, request(), Response(), "race-key", db, None)
        assert exc.value.status_code == 409

        first_lookup_skipped["done"] = False
        match_resp = Response()
        matched = receiver.create_event(original_body, request(), match_resp, "race-key", db, None)
        assert match_resp.status_code == 200
        assert matched.id == first.id


def test_database_unique_key_rolls_back_duplicate_transaction(database):
    with database() as db:
        db.add_all(
            [
                Event(event_type="test", payload={}, idempotency_key="same-key"),
                Event(event_type="test", payload={}, idempotency_key="same-key"),
            ]
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        assert db.scalar(select(func.count()).select_from(Event)) == 0


@pytest.mark.parametrize("query", ["limit=0", "limit=201", "offset=-1", "status=not_a_status", f"event_type={'a' * 256}"])
def test_list_events_validates_query_parameters(client, query):
    response = client.get(f"/v1/events?{query}", headers={"X-Request-ID": "bad-query"})
    assert response.status_code == 422
    assert response.headers["X-Request-ID"] == "bad-query"


@pytest.mark.parametrize("raw_number", ["NaN", "Infinity", "-Infinity"])
def test_event_rejects_non_rfc8259_json_numbers(client, raw_number):
    body = f'{{"event_type":"metric.recorded","payload":{{"x":{raw_number}}}}}'
    response = client.post(
        "/v1/events",
        headers={"Content-Type": "application/json", "X-Request-ID": "bad-json"},
        content=body,
    )
    assert response.status_code == 422
    assert response.headers["X-Request-ID"] == "bad-json"
    assert client.get("/v1/events").json()["total"] == 0


def test_replay_handles_database_failure_with_500_and_request_id(client, monkeypatch, caplog):
    from sqlalchemy.exc import SQLAlchemyError

    created = client.post("/v1/events", json={"event_type": "order.created", "payload": {"secret": "s3cr3t"}})
    assert created.status_code == 202
    event_id = created.json()["id"]

    def fail_save(*_args, **_kwargs):
        raise SQLAlchemyError("db write failed")

    monkeypatch.setattr(receiver, "save_event", fail_save)
    response = client.post(f"/v1/events/{event_id}/replay", headers={"X-Request-ID": "replay-err"})
    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "replay-err"
    assert "s3cr3t" not in response.text
    assert "s3cr3t" not in caplog.text
    assert "event_persist_failed" in caplog.text


def test_event_rejects_extra_fields_and_returns_request_id(client):
    response = client.post(
        "/v1/events",
        headers={"X-Request-ID": "unexpected-field"},
        json={"event_type": "ok", "payload": {}, "other": 1},
    )

    assert response.status_code == 422
    assert response.headers["X-Request-ID"] == "unexpected-field"
    body = response.json()
    assert body["error"]["code"] == "validation_error"
    assert body["error"]["request_id"] == "unexpected-field"
    assert body["error"]["details"][0]["loc"] == ["body", "other"]
    assert "input" not in body["error"]["details"][0]


@pytest.mark.parametrize(("value", "status"), [("é", 202), ("éa", 413)])
def test_event_payload_limit_counts_compact_utf8_bytes(client, monkeypatch, value, status):
    # The compact payload {"x":"é"} occupies exactly ten UTF-8 bytes.
    monkeypatch.setattr(receiver, "MAX_EVENT_PAYLOAD_BYTES", 10)
    response = client.post(
        "/v1/events",
        headers={"X-Request-ID": "payload-limit"},
        json={"event_type": "ok", "payload": {"x": value}},
    )

    assert response.status_code == status
    assert response.headers.get_list("X-Request-ID") == ["payload-limit"]
    if status == 202:
        assert response.json()["request_id"] == "payload-limit"


def test_replay_creates_a_new_event(database):
    with database() as db:
        original = receiver.create_event(
            receiver.EventCreate(event_type="user.created", payload={"id": 4}),
            request(),
            Response(),
            idempotency_key=None,
            db=db,
            _=None,
        )
        replay = receiver.replay_event(original.id, request(), Response(), db, None)
        assert replay.id != original.id
        assert replay.event_type == original.event_type
        page = receiver.list_events(limit=50, offset=0, status=None, event_type=None, db=db, _=None)
        assert page.total == 2


def test_configured_api_key_is_required(client, monkeypatch):
    created = client.post("/v1/events", json={"event_type": "auth.test", "payload": {"ok": True}})
    assert created.status_code == 202
    event_id = created.json()["id"]

    monkeypatch.setenv("RELAYGRID_API_KEY", "test-key")
    monkeypatch.delenv("RELAYGRID_AUTH_DISABLED", raising=False)

    endpoints = [
        ("POST", "/v1/events", {"json": {"event_type": "auth.test", "payload": {}}}),
        ("GET", "/v1/events", {}),
        ("GET", f"/v1/events/{event_id}", {}),
        ("GET", f"/v1/events/{event_id}/attempts", {}),
        ("POST", f"/v1/events/{event_id}/replay", {}),
    ]
    for method, path, kwargs in endpoints:
        for label, key in [("missing", None), ("empty", ""), ("wrong", "wrong-key")]:
            headers = {"X-Request-ID": f"auth-{label}"}
            if key is not None:
                headers["X-API-Key"] = key
            response = client.request(method, path, headers=headers, **kwargs)
            assert response.status_code == 401, (method, path, label)
            assert response.headers["X-Request-ID"] == f"auth-{label}"
            assert "test-key" not in response.text

    # Starlette decodes headers as latin-1; passing raw non-ASCII bytes must return 401, not 500.
    non_ascii = client.get(
        "/v1/events",
        headers=[(b"x-api-key", "é".encode("utf-8")), (b"x-request-id", b"auth-non-ascii")],
    )
    assert non_ascii.status_code == 401
    assert non_ascii.headers["X-Request-ID"] == "auth-non-ascii"

    authorized = client.get("/v1/events", headers={"X-API-Key": "test-key"})
    assert authorized.status_code == 200
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200


def test_auth_fails_closed_when_unconfigured_or_blank(client, monkeypatch):
    monkeypatch.delenv("RELAYGRID_AUTH_DISABLED", raising=False)

    monkeypatch.delenv("RELAYGRID_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="RELAYGRID_API_KEY"):
        receiver.validate_auth_config()
    response = client.get("/v1/events", headers={"X-Request-ID": "unconfigured-auth"})
    assert response.status_code == 401
    assert response.headers["X-Request-ID"] == "unconfigured-auth"

    monkeypatch.setenv("RELAYGRID_API_KEY", "")
    with pytest.raises(RuntimeError, match="empty or whitespace"):
        receiver.validate_auth_config()
    assert client.get("/v1/events").status_code == 401

    monkeypatch.setenv("RELAYGRID_API_KEY", "   ")
    monkeypatch.setenv("RELAYGRID_AUTH_DISABLED", "true")
    with pytest.raises(RuntimeError, match="empty or whitespace"):
        receiver.validate_auth_config()
    assert client.get("/v1/events").status_code == 401

    monkeypatch.setenv("RELAYGRID_API_KEY", "")
    monkeypatch.setenv("RELAYGRID_AUTH_DISABLED", "true")
    receiver.validate_auth_config()
    assert client.get("/v1/events").status_code == 200

    monkeypatch.delenv("RELAYGRID_API_KEY", raising=False)
    receiver.validate_auth_config()
    assert client.get("/v1/events").status_code == 200


def test_test_webhook_route_is_gated_by_env_flag(client, monkeypatch):
    monkeypatch.delenv("ENABLE_TEST_WEBHOOK", raising=False)
    assert client.post("/webhooks/test", json={"hello": "world"}).status_code == 404

    monkeypatch.setenv("ENABLE_TEST_WEBHOOK", "false")
    assert client.post("/webhooks/test", json={"hello": "world"}).status_code == 404

    monkeypatch.setenv("ENABLE_TEST_WEBHOOK", "true")
    enabled = client.post("/webhooks/test", json={"hello": "world"})
    assert enabled.status_code == 200
    assert enabled.json()["received"] is True
