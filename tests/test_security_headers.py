from uuid import UUID

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app.db.models import Event
from app.metrics import EVENTS_INGESTED_TOTAL
from app.receiver import main as receiver

EXPECTED_SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "permissions-policy": "camera=(), microphone=(), geolocation=()",
}


def _assert_security_headers(response) -> None:
    for name, expected in EXPECTED_SECURITY_HEADERS.items():
        assert response.headers.get(name) == expected, (name, response.headers)


def test_security_headers_present_on_success_docs_cors_and_errors(client, monkeypatch):
    # 200 OK routes & OpenAPI/Swagger
    for path in ("/health", "/ready", "/v1/events", "/docs", "/openapi.json"):
        res = client.get(path)
        assert res.status_code == 200, (path, res.status_code)
        _assert_security_headers(res)

    # 202 Accepted
    accepted = client.post(
        "/v1/events",
        json={"event_type": "order.created", "payload": {"id": 1}},
    )
    assert accepted.status_code == 202
    _assert_security_headers(accepted)

    # 404 Not Found
    not_found = client.get("/does-not-exist")
    assert not_found.status_code == 404
    _assert_security_headers(not_found)

    # 422 Validation Error
    bad = client.post("/v1/events", json={"event_type": ""})
    assert bad.status_code == 422
    _assert_security_headers(bad)

    # 401 Unauthorized
    monkeypatch.setenv("RELAYGRID_API_KEY", "secret-key")
    monkeypatch.setenv("RELAYGRID_AUTH_DISABLED", "false")
    unauth = client.get("/v1/events")
    assert unauth.status_code == 401
    _assert_security_headers(unauth)

    # CORS preflight OPTIONS
    origin = receiver.cors_origins[0] if receiver.cors_origins else "http://localhost:3000"
    preflight = client.options(
        "/v1/events",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
        },
    )
    assert preflight.status_code in (200, 204)
    _assert_security_headers(preflight)

    # Simulated 500 Internal Server Error
    monkeypatch.setenv("RELAYGRID_AUTH_DISABLED", "true")
    monkeypatch.delenv("RELAYGRID_API_KEY", raising=False)

    def boom(*_args, **_kwargs):
        raise SQLAlchemyError("db exploded")

    monkeypatch.setattr(receiver, "save_event", boom)
    with TestClient(receiver.app, raise_server_exceptions=False) as err_client:
        err_res = err_client.post(
            "/v1/events",
            json={"event_type": "order.fail", "payload": {"id": 2}},
        )
    assert err_res.status_code == 500
    _assert_security_headers(err_res)


def test_duplicate_request_id_generates_fresh_uuid(client):
    res = client.get(
        "/health",
        headers=[("X-Request-ID", "client-a"), ("X-Request-ID", "client-b")],
    )
    assert res.status_code == 200
    _assert_security_headers(res)
    values = res.headers.get_list("X-Request-ID")
    assert len(values) == 1
    assert values[0] not in ("client-a", "client-b")
    assert UUID(values[0]).version == 4


def test_duplicate_api_key_rejected_without_leaking_values(client, monkeypatch):
    valid_key = "valid-secret-key-123"
    other_key = "attacker-key-456"
    monkeypatch.setenv("RELAYGRID_API_KEY", valid_key)
    monkeypatch.setenv("RELAYGRID_AUTH_DISABLED", "false")

    res = client.get(
        "/v1/events",
        headers=[("X-API-Key", valid_key), ("X-API-Key", other_key)],
    )
    assert res.status_code == 401
    _assert_security_headers(res)
    assert valid_key not in res.text
    assert other_key not in res.text
    body = res.json()
    assert body["error"]["code"] == "unauthorized"


def test_duplicate_idempotency_key_rejected_and_records_metric(
    client, database, monkeypatch
):
    monkeypatch.setenv("METRICS_ENABLED", "true")
    before = EVENTS_INGESTED_TOTAL.labels(outcome="rejected")._value.get()

    for pair in (("k1", "k2"), ("same-key", "same-key")):
        res = client.post(
            "/v1/events",
            headers=[("Idempotency-Key", pair[0]), ("Idempotency-Key", pair[1])],
            json={"event_type": "order.dup", "payload": {"id": 1}},
        )
        assert res.status_code == 422
        _assert_security_headers(res)
        assert res.json()["error"]["code"] == "validation_error"
        assert pair[0] not in res.text
        assert pair[1] not in res.text

    after = EVENTS_INGESTED_TOTAL.labels(outcome="rejected")._value.get()
    assert after == before + 2

    with database() as db:
        count = db.scalar(select(func.count()).select_from(Event))
        assert count == 0
