import asyncio
import json

import pytest
from sqlalchemy import func, select

from app.db.models import Event
from app.receiver import main as receiver
from app.settings import load_settings

LIMIT = 200
HEADERS = {"Content-Type": "application/json", "X-Request-ID": "req-limit", "Idempotency-Key": "limit-1"}


@pytest.fixture(autouse=True)
def small_limit(monkeypatch):
    monkeypatch.setattr(receiver, "MAX_EVENT_BODY_BYTES", LIMIT)


def event_body(size):
    body = b'{"event_type":"a","payload":{}}'
    return body + b" " * (size - len(body))


def count_events(database):
    with database() as db:
        return db.scalar(select(func.count()).select_from(Event))


def assert_too_large(status, headers, body):
    assert status == 413
    assert headers["x-request-id"] == "req-limit"
    assert json.loads(body)["error"]["code"] == "payload_too_large"


def call_app(chunks, content_length=None):
    """Drive the ASGI app directly, so the declared length can disagree with the body."""
    headers = [(k.lower().encode(), v.encode()) for k, v in HEADERS.items()]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/events",
        "raw_path": b"/v1/events",
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 1234),
    }
    messages = [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]
    sent = []

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    asyncio.run(receiver.app(scope, receive, send))
    start = sent[0]
    return (
        start["status"],
        {k.decode().lower(): v.decode() for k, v in start["headers"]},
        b"".join(m.get("body", b"") for m in sent[1:]),
        len(messages),
    )


@pytest.mark.parametrize("content_length", [None, 10, LIMIT + 1])
def test_oversized_body_is_rejected_whatever_length_is_declared(client, database, content_length):
    body = event_body(LIMIT + 1)
    status, headers, response, _ = call_app([body[:50], body[50:]], content_length)

    assert_too_large(status, headers, response)
    assert count_events(database) == 0


def test_reading_stops_at_the_limit(client):
    *_, unread = call_app([b"x" * 150] * 10)

    assert unread == 8


@pytest.mark.parametrize("content_length", [None, 10, LIMIT])
def test_body_at_the_limit_is_accepted(client, database, content_length):
    body = event_body(LIMIT)
    status, *_ = call_app([body[:50], b"", body[50:]], content_length)

    assert status == 202
    assert count_events(database) == 1


def test_oversized_malformed_json_is_rejected_before_parsing(client):
    response = client.post("/v1/events", headers=HEADERS, content=b"{" * (LIMIT + 1))

    assert_too_large(response.status_code, response.headers, response.content)


def test_rejected_body_leaves_the_idempotency_key_free(client, database):
    rejected = client.post("/v1/events", headers=HEADERS, content=event_body(LIMIT + 1))
    accepted = client.post("/v1/events", headers=HEADERS, content=event_body(LIMIT))

    assert rejected.status_code == 413
    assert accepted.status_code == 202
    assert count_events(database) == 1


def test_payload_limit_still_applies_within_the_body_limit(client, monkeypatch):
    monkeypatch.setattr(receiver, "MAX_EVENT_PAYLOAD_BYTES", 1)
    response = client.post("/v1/events", headers=HEADERS, content=event_body(LIMIT))

    assert response.status_code == 413
    assert response.json()["error"]["message"] == "Event payload exceeds configured size limit"


def test_other_routes_are_not_limited(client):
    response = client.post("/webhooks/test", json={"data": "x" * LIMIT})

    assert response.status_code != 413


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, 1_114_112),
        ({"MAX_EVENT_PAYLOAD_BYTES": "2000000"}, 2_065_536),
        ({"MAX_EVENT_BODY_BYTES": ""}, 1_114_112),
        ({"MAX_EVENT_BODY_BYTES": "4096"}, 4096),
    ],
)
def test_body_limit_setting(env, expected):
    settings = load_settings({"DATABASE_URL": "sqlite://", **env})

    assert settings.api.max_event_body_bytes == expected
