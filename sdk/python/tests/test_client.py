import asyncio
import hashlib
import hmac

import httpx
import pytest

from arealis_sdk import (
    AsyncRelayGridClient,
    AuthenticationError,
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    RateLimitError,
    RelayGridAPIError,
    RelayGridClient,
    verify_webhook_signature,
)


EVENT = {
    "id": "event-1",
    "event_type": "order.created",
    "payload": {"order": 4},
    "status": "pending",
    "attempts": 0,
    "created_at": "2026-01-01T00:00:00Z",
    "delivered_at": None,
    "next_attempt_at": None,
    "last_error": None,
    "request_id": "req-1",
}
ATTEMPT = {
    "id": "attempt-1",
    "attempt_number": 1,
    "status": "delivered",
    "started_at": "2026-01-01T00:00:00Z",
    "completed_at": "2026-01-01T00:00:01Z",
    "response_status": 204,
    "error": None,
    "duration_ms": 1000,
    "next_retry_at": None,
}


def test_sync_methods_use_api_shapes_and_headers():
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/v1/events" and request.method == "POST":
            return httpx.Response(
                201, json=EVENT, headers={"X-Request-ID": "req-response"}
            )
        if request.url.path == "/v1/events" and request.method == "GET":
            return httpx.Response(
                200, json={"items": [EVENT], "total": 1, "limit": 1, "offset": 0}
            )
        if request.url.path.endswith("/attempts"):
            return httpx.Response(200, json=[ATTEMPT])
        return httpx.Response(202, json=EVENT)

    with RelayGridClient(
        "https://api.example/",
        api_key="key-secret",
        transport=httpx.MockTransport(handler),
    ) as client:
        sent = client.send_event(
            "order.created",
            {"order": 4},
            idempotency_key="order-4",
            request_id="req-sent",
        )
        page = client.list_events(limit=1, status="pending")
        assert client.get_event("event-1") == sent.event
        attempts = client.list_attempts("event-1")
        assert client.replay_event("event-1") == sent.event

    assert client._client.is_closed
    assert sent.duplicate is False
    assert sent.request_id == "req-response"
    assert page.total == 1 and page.items[0].id == "event-1"
    assert attempts[0].response_status == 204
    assert calls[0].headers["X-API-Key"] == "key-secret"
    assert calls[0].headers["Idempotency-Key"] == "order-4"
    assert calls[0].headers["X-Request-ID"] == "req-sent"
    assert calls[-1].method == "POST" and calls[-1].url.path.endswith("/replay")


@pytest.mark.parametrize(
    ("status", "error_type"),
    [
        (401, AuthenticationError),
        (404, NotFoundError),
        (409, ConflictError),
        (413, PayloadTooLargeError),
        (429, RateLimitError),
        (422, RelayGridAPIError),
    ],
)
def test_error_mapping_and_request_id(status, error_type):
    def handler(_request):
        return httpx.Response(
            status,
            json={"detail": "safe error"},
            headers={"X-Request-ID": "req-error"},
        )

    with RelayGridClient(
        "https://api.example", transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(error_type) as raised:
            client.get_event("missing")
    assert raised.value.status_code == status
    assert raised.value.request_id == "req-error"
    assert raised.value.detail == "safe error"


def test_malformed_proxy_error_is_preserved_without_json_assumption():
    def handler(_request):
        return httpx.Response(502, text="<h1>Bad Gateway</h1>")

    with RelayGridClient(
        "https://api.example", max_retries=0, transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(RelayGridAPIError) as raised:
            client.get_event("event-1")
    assert raised.value.detail == "<h1>Bad Gateway</h1>"


def test_retry_after_on_idempotent_post_and_no_retry_without_key():
    calls = []
    delays = []

    def handler(request):
        calls.append(request)
        if not request.headers.get("Idempotency-Key") or len(calls) == 2:
            return httpx.Response(
                429, headers={"Retry-After": "3"}, json={"detail": "slow down"}
            )
        return httpx.Response(201, json=EVENT)

    with RelayGridClient(
        "https://api.example",
        transport=httpx.MockTransport(handler),
        sleep=delays.append,
    ) as client:
        with pytest.raises(RateLimitError):
            client.send_event("order.created", {})
        result = client.send_event("order.created", {}, idempotency_key="safe-key")
    assert len(calls) == 3
    assert result.event.id == "event-1"
    assert delays == [3.0]


def test_idempotent_duplicate_response_is_marked():
    def handler(_request):
        return httpx.Response(
            200, json=EVENT, headers={"X-Request-ID": "req-duplicate"}
        )

    with RelayGridClient(
        "https://api.example", transport=httpx.MockTransport(handler)
    ) as client:
        result = client.send_event("order.created", {}, idempotency_key="stable-key")
    assert result.duplicate
    assert result.request_id == "req-duplicate"


def test_per_call_timeout_is_forwarded():
    seen = []

    def handler(request):
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json=EVENT)

    with RelayGridClient(
        "https://api.example", transport=httpx.MockTransport(handler)
    ) as client:
        client.get_event("event-1", timeout=2.5)
    assert seen[0]["read"] == 2.5


def test_retry_settings_are_bounded():
    with pytest.raises(ValueError):
        RelayGridClient("https://api.example", max_retries=11)
    with pytest.raises(ValueError):
        RelayGridClient("https://api.example", max_retry_after=float("inf"))


def test_async_methods_retry_and_close():
    calls = []

    async def run():
        async def handler(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(
                    503, headers={"Retry-After": "0"}, json={"detail": "retry"}
                )
            return httpx.Response(200, json=EVENT)

        async with AsyncRelayGridClient(
            "https://api.example", transport=httpx.MockTransport(handler)
        ) as client:
            event = await client.get_event("event-1")
            return event, client

    event, client = asyncio.run(run())
    assert event.id == "event-1"
    assert client._client.is_closed
    assert len(calls) == 2


def test_signature_helper_validates_exact_bytes():
    body = b'{"event_type":"order.created","payload":{"order":4}}'
    digest = hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    signature = "sha256=" + digest
    assert verify_webhook_signature(body, "secret", signature)
    assert not verify_webhook_signature(body + b" ", "secret", signature)
    assert not verify_webhook_signature(body, "wrong", signature)
