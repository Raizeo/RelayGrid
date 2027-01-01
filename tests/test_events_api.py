import base64
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException, Response
from sqlalchemy import event as sa_event
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request

from app.db.models import Event
from app.receiver import main as receiver
from app.worker import main as worker


def _seed_events(database, count=5):
    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    attempt_counts = [2, 1, 2, 3, 1]
    with database() as db:
        events = [
            Event(
                event_type="order.created" if index % 2 == 0 else "payment.succeeded",
                payload={"index": index},
                status="pending" if index % 2 == 0 else "delivered",
                attempts=attempt_counts[index % len(attempt_counts)],
                created_at=now - timedelta(minutes=index),
                delivered_at=now - timedelta(minutes=index) if index % 2 else None,
                request_id=f"req-{index}",
            )
            for index in range(count)
        ]
        db.add_all(events)
        db.commit()
        return [str(event.id) for event in events]


@contextmanager
def _capture_statements(database):
    with database() as db:
        engine = db.get_bind()
    statements = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    sa_event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        sa_event.remove(engine, "before_cursor_execute", before_cursor_execute)


def _flip_char(value, index=0):
    replacement = "A" if value[index] != "A" else "B"
    return value[:index] + replacement + value[index + 1 :]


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


@pytest.mark.parametrize(
    "query",
    [
        "limit=0",
        "limit=201",
        "offset=-1",
        "status=not_a_status",
        f"event_type={'a' * 256}",
        "created_after=2026-01-01T00:00:00",
        "created_after=2026-02-01T00:00:00Z&created_before=2026-01-01T00:00:00Z",
    ],
)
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


def post_raw(client, key, payload):
    """Send the payload exactly as written, because json= would rewrite the numbers."""
    return client.post(
        "/v1/events",
        headers={"Content-Type": "application/json", "Idempotency-Key": key},
        content=f'{{"event_type":"order.created","payload":{payload}}}',
    )


@pytest.mark.parametrize(
    ("first", "retry"),
    [
        ('{"n":1e2}', '{"n":1e2}'),
        ('{"n":1e2}', '{"n":100}'),
        ('{"n":100.0}', '{"n":100}'),
        ('{"n":-0.0}', '{"n":-0.0}'),
        ('{"n":-0.0}', '{"n":0}'),
        ('{"n":1e16}', '{"n":1e16}'),
        ('{"n":1e23}', '{"n":1e23}'),
        ('{"a":{"x":1,"y":[-0.0,1e2]},"b":true}', '{"b":true,"a":{"y":[-0.0,1e2],"x":1}}'),
    ],
)
def test_retry_with_equal_numbers_returns_the_original_event(client, first, retry):
    created = post_raw(client, "numbers", first)
    repeated = post_raw(client, "numbers", retry)

    assert (created.status_code, repeated.status_code) == (202, 200)
    assert repeated.json()["id"] == created.json()["id"]


@pytest.mark.parametrize(
    ("first", "retry"),
    [
        ('{"n":true}', '{"n":1}'),
        ('{"n":false}', '{"n":0}'),
        ('{"n":[1,2]}', '{"n":[2,1]}'),
        ('{"n":100}', '{"n":100.5}'),
    ],
)
def test_retry_with_a_different_value_is_a_conflict(client, first, retry):
    assert post_raw(client, "numbers", first).status_code == 202
    conflict = post_raw(client, "numbers", retry)

    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "conflict"
    assert conflict.json()["error"]["message"] == "Idempotency key already used with a different event payload"


def logged(caplog, message):
    return [record for record in caplog.records if record.getMessage() == message]


def test_duplicate_and_conflict_logs_have_ids_but_no_key_or_payload(client, caplog):
    def post(payload, request_id):
        return client.post(
            "/v1/events",
            headers={"Idempotency-Key": "secret-key", "X-Request-ID": request_id},
            json={"event_type": "order.created", "payload": payload},
        )

    with caplog.at_level("INFO", logger="relaygrid.api"):
        event_id = post({"card": "secret-one"}, "req-1").json()["id"]
        assert post({"card": "secret-one"}, "req-2").status_code == 200
        assert post({"card": "secret-two"}, "req-3").status_code == 409

    (duplicate,) = logged(caplog, "event_duplicate")
    (conflict,) = logged(caplog, "event_idempotency_conflict")
    assert duplicate.fields == {"event_id": event_id, "request_id": "req-2"}
    assert conflict.fields == {"event_id": event_id, "request_id": "req-3"}
    formatter = receiver.JsonFormatter()
    assert "secret" not in "".join(formatter.format(record) for record in (duplicate, conflict))


def create(client, payload, **headers):
    response = client.post(
        "/v1/events", headers=headers, json={"event_type": "order.created", "payload": payload}
    )
    assert response.status_code == 202
    return response.json()["id"]


def replay(client, event_id, key=None):
    headers = {} if key is None else {"Idempotency-Key": key}
    return client.post(f"/v1/events/{event_id}/replay", headers=headers)


def test_replay_with_a_key_creates_one_event(client, caplog):
    event_id = create(client, {"n": 1})
    with caplog.at_level("INFO", logger="relaygrid.api"):
        first = replay(client, event_id, "secret-key")
        second = replay(client, event_id, "secret-key")

    assert (first.status_code, second.status_code) == (202, 200)
    assert first.json()["id"] == second.json()["id"] != event_id
    assert client.get("/v1/events").json()["total"] == 2
    (duplicate,) = logged(caplog, "event_duplicate")
    assert duplicate.fields["event_id"] == first.json()["id"]
    assert "secret-key" not in receiver.JsonFormatter().format(duplicate)


def test_replay_key_of_another_event_is_a_conflict(client, caplog):
    # The same content, so only the id of the source event tells them apart.
    first_id, second_id = create(client, {"card": "secret"}), create(client, {"card": "secret"})
    replayed = replay(client, first_id, "secret-key")
    with caplog.at_level("INFO", logger="relaygrid.api"):
        conflict = replay(client, second_id, "secret-key")

    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "conflict"
    assert conflict.json()["error"]["message"] == "Idempotency key already used to replay a different event"
    assert client.get("/v1/events").json()["total"] == 3
    (record,) = logged(caplog, "event_idempotency_conflict")
    assert record.fields["event_id"] == replayed.json()["id"]
    assert "secret" not in receiver.JsonFormatter().format(record)


def test_replay_keys_and_ingestion_keys_are_separate(client):
    event_id = create(client, {"n": 1}, **{"Idempotency-Key": "shared"})

    replayed = replay(client, event_id, "shared")
    assert replayed.status_code == 202
    assert replayed.json()["id"] != event_id

    # And the other way round: a key that a replay used first.
    assert replay(client, event_id, "replay-first").status_code == 202
    assert create(client, {"n": 2}, **{"Idempotency-Key": "replay-first"}) != event_id


@pytest.mark.parametrize("key", ["", "bad key", "a" * 256])
def test_replay_rejects_a_malformed_key(client, key):
    event_id = create(client, {"n": 1})
    response = replay(client, event_id, key)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["message"] == "Invalid Idempotency-Key"
    assert client.get("/v1/events").json()["total"] == 1


def test_replay_accepts_the_longest_key(client):
    event_id = create(client, {"n": 1})
    assert replay(client, event_id, "a" * 255).status_code == 202
    assert replay(client, event_id, "a" * 255).status_code == 200


def test_replay_without_a_key_creates_an_event_each_time(client):
    event_id = create(client, {"n": 1})
    responses = [replay(client, event_id) for _ in range(2)]

    assert [response.status_code for response in responses] == [202, 202]
    assert len({event_id, *(response.json()["id"] for response in responses)}) == 3


def test_replay_retry_works_after_the_source_event_was_deleted(client, database):
    event_id = create(client, {"n": 1})
    replay_id = replay(client, event_id, "retry").json()["id"]
    with database() as db:
        db.delete(db.get(Event, UUID(event_id)))
        db.commit()

    retried = replay(client, event_id, "retry")
    assert (retried.status_code, retried.json()["id"]) == (200, replay_id)
    assert replay(client, event_id, "new").status_code == 404


@pytest.mark.parametrize(
    ("sort", "expected_indexes"),
    [
        ("newest", [0, 1, 2, 3, 4]),
        ("oldest", [4, 3, 2, 1, 0]),
        ("attempts_desc", [3, 0, 2, 1, 4]),
    ],
)
def test_signed_cursor_paginates_events_for_all_sorts(
    client, database, sort, expected_indexes
):
    ids = _seed_events(database)

    collected = []
    cursor = None
    pages = 0
    while True:
        params = {"limit": 2, "sort": sort}
        if cursor is not None:
            params["cursor"] = cursor
        response = client.get("/v1/events", params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total"] == 5
        collected.extend(item["id"] for item in body["items"])
        pages += 1
        if not body["has_more"]:
            assert body["next_cursor"] is None
            break
        assert body["next_cursor"]
        cursor = body["next_cursor"]
        assert pages < 10

    assert pages == 3
    assert collected == [ids[index] for index in expected_indexes]


def test_signed_cursor_paginates_events_with_filters_preserved(client, database):
    ids = _seed_events(database)

    collected = []
    cursor = None
    while True:
        params = {
            "limit": 1,
            "sort": "newest",
            "event_type": "order.created",
            "status": "pending",
        }
        if cursor is not None:
            params["cursor"] = cursor
        response = client.get("/v1/events", params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total"] == 3
        for item in body["items"]:
            assert item["event_type"] == "order.created"
            assert item["status"] == "pending"
        collected.extend(item["id"] for item in body["items"])
        if not body["has_more"]:
            break
        cursor = body["next_cursor"]
        assert cursor

    assert collected == [ids[0], ids[2], ids[4]]


def test_invalid_event_cursors_return_422_error_envelope(client, database):
    _seed_events(database, 3)
    first = client.get("/v1/events", params={"limit": 1, "sort": "newest"})
    assert first.status_code == 200
    token = first.json()["next_cursor"]
    assert token
    payload_part, signature_part = token.split(".")
    legacy = base64.urlsafe_b64encode(
        json.dumps(
            {"v": 1, "sort": "newest", "filters": {}, "last": {}},
            sort_keys=True,
        ).encode()
    ).decode().rstrip("=")

    cases = [
        (
            "tampered-payload",
            {"limit": 1, "sort": "newest", "cursor": _flip_char(payload_part) + "." + signature_part},
        ),
        (
            "tampered-signature",
            {"limit": 1, "sort": "newest", "cursor": payload_part + "." + _flip_char(signature_part)},
        ),
        ("changed-sort", {"limit": 1, "sort": "oldest", "cursor": token}),
        (
            "changed-filter",
            {
                "limit": 1,
                "sort": "newest",
                "event_type": "payment.succeeded",
                "cursor": token,
            },
        ),
        (
            "changed-status",
            {"limit": 1, "sort": "newest", "status": "delivered", "cursor": token},
        ),
        ("oversized", {"limit": 1, "sort": "newest", "cursor": "a" * 2049}),
        ("unsigned", {"limit": 1, "sort": "newest", "cursor": legacy}),
    ]

    for label, params in cases:
        response = client.get(
            "/v1/events",
            params=params,
            headers={"X-Request-ID": f"cursor-{label}"},
        )
        assert response.status_code == 422, label
        assert response.headers["X-Request-ID"] == f"cursor-{label}"
        body = response.json()
        assert set(body) == {"error"}, label
        assert body["error"]["code"] == "validation_error", label
        assert body["error"]["request_id"] == f"cursor-{label}"
        assert body["error"]["details"][0]["type"] == "value_error"
        assert body["error"]["details"][0]["loc"] == ["query", "cursor"]


def test_events_include_total_false_skips_count_query_and_returns_null(client, database):
    _seed_events(database, 5)

    with _capture_statements(database) as statements:
        first = client.get("/v1/events", params={"limit": 2, "include_total": "false"})
        assert first.status_code == 200
        body = first.json()
        assert body["total"] is None
        assert body["has_more"] is True
        assert body["next_cursor"]
        assert len(body["items"]) == 2
        assert any("from events" in statement.lower() for statement in statements), statements
        assert not any("count(" in statement.lower() for statement in statements), statements

        statements.clear()
        second = client.get(
            "/v1/events",
            params={
                "limit": 2,
                "include_total": "false",
                "cursor": body["next_cursor"],
            },
        )
        assert second.status_code == 200
        second_body = second.json()
        assert second_body["total"] is None
        assert len(second_body["items"]) == 2
        assert any("from events" in statement.lower() for statement in statements), statements
        assert not any("count(" in statement.lower() for statement in statements), statements

        statements.clear()
        default = client.get("/v1/events", params={"limit": 2})
        assert default.status_code == 200
        assert default.json()["total"] == 5
        assert any("count(" in statement.lower() for statement in statements), statements


def test_cursor_key_derives_from_api_key_and_rotation_invalidates_cursors(
    client, database, monkeypatch
):
    _seed_events(database, 3)
    monkeypatch.delenv("CURSOR_SIGNING_SECRET", raising=False)
    monkeypatch.delenv("RELAYGRID_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("RELAYGRID_API_KEY", "first-api-key")
    headers = {"X-API-Key": "first-api-key"}

    page = client.get("/v1/events", params={"limit": 2}, headers=headers)
    assert page.status_code == 200
    token = page.json()["next_cursor"]
    assert token
    follow = client.get(
        "/v1/events",
        params={"limit": 2, "cursor": token},
        headers=headers,
    )
    assert follow.status_code == 200
    assert len(follow.json()["items"]) == 1

    monkeypatch.setenv("RELAYGRID_API_KEY", "second-api-key")
    rotated = client.get(
        "/v1/events",
        params={"limit": 2, "cursor": token},
        headers={"X-API-Key": "second-api-key"},
    )
    assert rotated.status_code == 422
    assert rotated.json()["error"]["code"] == "validation_error"


def test_cursor_signing_secret_rotation_rejects_old_cursors(
    client, database, monkeypatch
):
    _seed_events(database, 4)
    monkeypatch.setenv("CURSOR_SIGNING_SECRET", "cursor-secret-one")

    first = client.get("/v1/events", params={"limit": 2})
    assert first.status_code == 200
    token = first.json()["next_cursor"]
    assert token
    assert client.get("/v1/events", params={"limit": 2, "cursor": token}).status_code == 200

    monkeypatch.setenv("CURSOR_SIGNING_SECRET", "cursor-secret-two")
    rejected = client.get("/v1/events", params={"limit": 2, "cursor": token})
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "validation_error"

    refreshed = client.get("/v1/events", params={"limit": 2})
    assert refreshed.status_code == 200
    refreshed_token = refreshed.json()["next_cursor"]
    assert refreshed_token and refreshed_token != token
    assert (
        client.get(
            "/v1/events",
            params={"limit": 2, "cursor": refreshed_token},
        ).status_code
        == 200
    )
