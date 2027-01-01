from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

import app.receiver.main as receiver
from app.receiver.errors import ErrorCode, build_error_response, error_code_for_status


def _assert_error_envelope(
    response,
    *,
    status_code: int,
    expected_code: str,
    expected_request_id: str | None = None,
):
    assert response.status_code == status_code
    body = response.json()
    assert set(body.keys()) == {"error"}
    err = body["error"]
    assert err["code"] == expected_code
    assert isinstance(err["message"], str) and len(err["message"]) > 0
    assert isinstance(err["request_id"], str) and len(err["request_id"]) > 0
    assert response.headers["X-Request-ID"] == err["request_id"]
    if expected_request_id is not None:
        assert err["request_id"] == expected_request_id
    return err


def test_validation_error_envelope_omits_raw_input(client):
    secret_value = "super-sensitive-token-value"
    response = client.post(
        "/v1/events",
        headers={"X-Request-ID": "val-req-1"},
        json={"event_type": "", "payload": {"secret": secret_value}, "extra_field": secret_value},
    )

    err = _assert_error_envelope(
        response,
        status_code=422,
        expected_code=ErrorCode.VALIDATION_ERROR,
        expected_request_id="val-req-1",
    )
    assert secret_value not in response.text
    assert isinstance(err["details"], list) and len(err["details"]) >= 1
    for item in err["details"]:
        assert set(item.keys()) == {"loc", "msg", "type"}


def test_invalid_idempotency_key_uses_validation_error_envelope(client):
    response = client.post(
        "/v1/events",
        headers={"Idempotency-Key": "bad key with spaces!", "X-Request-ID": "idem-bad-1"},
        json={"event_type": "order.created", "payload": {"id": "1"}},
    )
    err = _assert_error_envelope(
        response,
        status_code=422,
        expected_code=ErrorCode.VALIDATION_ERROR,
        expected_request_id="idem-bad-1",
    )
    assert err["message"] == "Invalid Idempotency-Key"


def test_auth_error_uses_standardized_envelope(client, monkeypatch):
    monkeypatch.setenv("RELAYGRID_API_KEY", "expected-secret-key")
    monkeypatch.setenv("RELAYGRID_AUTH_DISABLED", "false")

    response = client.get("/v1/events", headers={"X-Request-ID": "auth-req-1"})
    err = _assert_error_envelope(
        response,
        status_code=401,
        expected_code=ErrorCode.UNAUTHORIZED,
        expected_request_id="auth-req-1",
    )
    assert err["message"] == "Invalid or missing API key"


def test_not_found_errors_use_standardized_envelope(client):
    missing_event = client.get(f"/v1/events/{uuid4()}", headers={"X-Request-ID": "nf-event"})
    err = _assert_error_envelope(
        missing_event,
        status_code=404,
        expected_code=ErrorCode.NOT_FOUND,
        expected_request_id="nf-event",
    )
    assert err["message"] == "Event not found"

    unknown_route = client.get("/v1/does-not-exist", headers={"X-Request-ID": "nf-route"})
    _assert_error_envelope(
        unknown_route,
        status_code=404,
        expected_code=ErrorCode.NOT_FOUND,
        expected_request_id="nf-route",
    )


def test_conflict_error_uses_standardized_envelope(client):
    first = client.post(
        "/v1/events",
        headers={"Idempotency-Key": "dup-key-1"},
        json={"event_type": "order.created", "payload": {"amount": 100}},
    )
    assert first.status_code == 202

    conflict = client.post(
        "/v1/events",
        headers={"Idempotency-Key": "dup-key-1", "X-Request-ID": "conflict-1"},
        json={"event_type": "order.created", "payload": {"amount": 200}},
    )
    _assert_error_envelope(
        conflict,
        status_code=409,
        expected_code=ErrorCode.CONFLICT,
        expected_request_id="conflict-1",
    )


def test_payload_too_large_uses_standardized_envelope(client, monkeypatch):
    monkeypatch.setattr(receiver, "MAX_EVENT_PAYLOAD_BYTES", 10)
    response = client.post(
        "/v1/events",
        headers={"X-Request-ID": "too-large-1"},
        json={"event_type": "order.created", "payload": {"secret": "too-long-payload"}},
    )
    err = _assert_error_envelope(
        response,
        status_code=413,
        expected_code=ErrorCode.PAYLOAD_TOO_LARGE,
        expected_request_id="too-large-1",
    )
    assert "too-long-payload" not in response.text
    assert err["message"] == "Event payload exceeds configured size limit"


def test_rate_limit_error_code_and_envelope():
    assert error_code_for_status(429) == ErrorCode.RATE_LIMITED
    resp = build_error_response(
        status_code=429,
        code=ErrorCode.RATE_LIMITED,
        message="Rate limit exceeded",
        request_id="rl-req-1",
    )
    assert resp.status_code == 429
    assert resp.headers["X-Request-ID"] == "rl-req-1"
    import json

    parsed = json.loads(resp.body)
    assert parsed == {
        "error": {
            "code": "rate_limited",
            "message": "Rate limit exceeded",
            "request_id": "rl-req-1",
        }
    }


def test_internal_server_error_uses_standardized_envelope_and_hides_internals(client, monkeypatch):
    def fail_save(*_args, **_kwargs):
        raise SQLAlchemyError("internal db connection string secret")

    created = client.post("/v1/events", json={"event_type": "order.created", "payload": {"id": 1}})
    assert created.status_code == 202
    event_id = created.json()["id"]

    monkeypatch.setattr(receiver, "save_event", fail_save)
    response = client.post(f"/v1/events/{event_id}/replay", headers={"X-Request-ID": "err-500-1"})
    err = _assert_error_envelope(
        response,
        status_code=500,
        expected_code=ErrorCode.INTERNAL_ERROR,
        expected_request_id="err-500-1",
    )
    assert "secret" not in response.text
    assert err["message"] == "Failed to persist event"


def test_unhandled_exception_returns_internal_error_envelope(monkeypatch):
    def explode(*_args, **_kwargs):
        raise RuntimeError("unexpected boom with secret")

    monkeypatch.setattr(receiver, "render_metrics", explode)
    monkeypatch.setenv("METRICS_ENABLED", "true")
    monkeypatch.setenv("RELAYGRID_AUTH_DISABLED", "true")

    with TestClient(receiver.app, raise_server_exceptions=False) as tc:
        response = tc.get("/metrics", headers={"X-Request-ID": "unhandled-1"})

    err = _assert_error_envelope(
        response,
        status_code=500,
        expected_code=ErrorCode.INTERNAL_ERROR,
        expected_request_id="unhandled-1",
    )
    assert "boom" not in response.text
    assert "secret" not in response.text
    assert err["message"] == "Internal server error"


def test_service_unavailable_uses_standardized_envelope(client, monkeypatch):
    def fail_db():
        class FailingSession:
            def execute(self, *_args, **_kwargs):
                raise SQLAlchemyError("db down")

            def close(self):
                pass

        yield FailingSession()

    receiver.app.dependency_overrides[receiver.get_db] = fail_db
    try:
        response = client.get("/health", headers={"X-Request-ID": "health-503"})
    finally:
        receiver.app.dependency_overrides.pop(receiver.get_db, None)

    _assert_error_envelope(
        response,
        status_code=503,
        expected_code=ErrorCode.SERVICE_UNAVAILABLE,
        expected_request_id="health-503",
    )


def test_openapi_documents_shared_error_envelope(client):
    receiver.app.openapi_schema = None
    response = client.get("/openapi.json")
    assert response.status_code == 200
    spec = response.json()

    schemas = spec["components"]["schemas"]
    assert "ErrorEnvelope" in schemas
    assert "ErrorBody" in schemas
    assert "ErrorDetail" in schemas
    assert "ErrorCode" in schemas
    assert "HTTPValidationError" not in schemas
    assert "ValidationError" not in schemas

    create_responses = spec["paths"]["/v1/events"]["post"]["responses"]
    assert create_responses["422"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ErrorEnvelope"
    }
    assert create_responses["409"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ErrorEnvelope"
    }
    assert create_responses["500"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ErrorEnvelope"
    }
