# Arealis Python SDK

Small HTTPX based clients for Arealis event ingestion and inspection. The SDK
is isolated from the API and worker dependencies.

## Install

```sh
python -m pip install .
```

## Send an event and inspect it

```python
from arealis_sdk import RelayGridClient

with RelayGridClient("http://localhost:8001", api_key="your-api-key") as client:
    result = client.send_event(
        "payment.succeeded",
        {"payment_id": "pay_456", "amount": 1500},
        idempotency_key="payment-pay_456",
        request_id="checkout-456",
    )
    print(result.event.id, result.duplicate, result.request_id)
    page = client.list_events(limit=20, status="pending")
    event = client.get_event(result.event.id)
    attempts = client.list_attempts(event.id)
    replay = client.replay_event(event.id)
```

Use `AsyncRelayGridClient` with `async with` and `await` for the same methods.
Both clients accept a per-call `timeout` override. The constructor timeout is
used when no override is passed.

`send_event` returns a `SendEventResult`; `duplicate` is true for the API's
HTTP 200 idempotent response and false for a newly accepted HTTP 201 event.
The API returns event objects with `id`, `event_type`, `payload`, `status`,
`attempts`, timestamps, `last_error`, and `request_id`. Event listing returns
an `EventPage` with `items`, `total`, `limit`, and `offset`.

## Errors and retries

`AuthenticationError`, `NotFoundError`, `ConflictError`,
`PayloadTooLargeError`, and `RateLimitError` map to HTTP 401, 404, 409, 413,
and 429. Other responses, including validation 422 and proxy HTML errors,
raise `RelayGridAPIError`. Every API exception has `status_code`, `request_id`,
and `detail` attributes. The SDK never prints or logs credentials or request
payloads.

GET methods retry 429 and transient 5xx responses up to `max_retries` times.
`send_event` does so only when an `idempotency_key` is explicitly supplied.
`replay_event` is never retried because replay creates a new event. A valid
`Retry-After` delta or HTTP date is honored up to `max_retry_after` seconds;
when absent or malformed, a short capped exponential delay is used. HTTPX
network errors pass through unchanged.

## Verify a signed webhook body

```python
from arealis_sdk import verify_webhook_signature

valid = verify_webhook_signature(
    raw_request_body,
    secret,
    signature_value_from_configured_header,
)
```

The helper checks the exact raw bytes using HMAC-SHA256 and constant-time
comparison. Its default signature value format is `sha256=<lowercase hex>`;
pass `prefix=""` if the configured signing contract provides only the hex
digest. Read the signature from the header configured by the deployment.
Verify before decoding or re-serializing JSON.

## Tests

```sh
python -m pip install -e '.[test]'
python -m pytest
```
