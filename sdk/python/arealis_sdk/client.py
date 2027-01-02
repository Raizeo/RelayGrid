"""Synchronous and asynchronous clients for the Arealis HTTP API."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import time
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Mapping
from urllib.parse import quote

import httpx

Timeout = float | httpx.Timeout | None
MAX_RETRIES = 10


def _validate_retry_settings(max_retries: int, max_retry_after: float) -> None:
    if (
        isinstance(max_retries, bool)
        or not isinstance(max_retries, int)
        or not 0 <= max_retries <= MAX_RETRIES
    ):
        raise ValueError(f"max_retries must be an integer between 0 and {MAX_RETRIES}")
    if not math.isfinite(max_retry_after) or max_retry_after < 0:
        raise ValueError("max_retry_after must be finite and non-negative")


@dataclass(frozen=True, slots=True)
class Event:
    id: str
    event_type: str
    payload: dict[str, Any]
    status: str
    attempts: int = 0
    created_at: str | None = None
    delivered_at: str | None = None
    next_attempt_at: str | None = None
    last_error: str | None = None
    request_id: str | None = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Event:
        return cls(
            id=str(data["id"]),
            event_type=str(data["event_type"]),
            payload=dict(data["payload"]),
            status=str(data["status"]),
            attempts=int(data.get("attempts", 0)),
            created_at=data.get("created_at"),
            delivered_at=data.get("delivered_at"),
            next_attempt_at=data.get("next_attempt_at"),
            last_error=data.get("last_error"),
            request_id=data.get("request_id"),
        )


@dataclass(frozen=True, slots=True)
class Attempt:
    id: str
    attempt_number: int
    status: str
    started_at: str
    completed_at: str | None
    response_status: int | None
    error: str | None
    duration_ms: int | None
    next_retry_at: str | None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Attempt:
        return cls(**{field: data.get(field) for field in cls.__dataclass_fields__})


@dataclass(frozen=True, slots=True)
class EventPage:
    items: tuple[Event, ...]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True, slots=True)
class SendEventResult:
    event: Event
    duplicate: bool
    request_id: str | None


class RelayGridAPIError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        request_id: str | None,
        detail: Any,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.request_id = request_id
        self.detail = detail


class AuthenticationError(RelayGridAPIError):
    pass


class ConflictError(RelayGridAPIError):
    pass


class PayloadTooLargeError(RelayGridAPIError):
    pass


class NotFoundError(RelayGridAPIError):
    pass


class RateLimitError(RelayGridAPIError):
    pass


_ERROR_TYPES = {
    401: AuthenticationError,
    404: NotFoundError,
    409: ConflictError,
    413: PayloadTooLargeError,
    429: RateLimitError,
}


def _parse_error(response: httpx.Response) -> RelayGridAPIError:
    try:
        body = response.json()
    except (ValueError, json.JSONDecodeError):
        body = response.text
    detail = body.get("detail", body) if isinstance(body, dict) else body
    message = (
        detail
        if isinstance(detail, str)
        else f"Arealis API returned HTTP {response.status_code}"
    )
    error_type = _ERROR_TYPES.get(response.status_code, RelayGridAPIError)
    return error_type(
        message,
        status_code=response.status_code,
        request_id=response.headers.get("X-Request-ID"),
        detail=detail,
    )


def _retry_after(response: httpx.Response, cap: float, retry_index: int) -> float:
    value = response.headers.get("Retry-After")
    if value is None:
        return min(cap, 0.25 * (2**retry_index))
    try:
        delay = float(value)
    except ValueError:
        try:
            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            delay = (target - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return min(cap, 0.25 * (2**retry_index))
    return min(cap, max(0.0, delay))


def verify_webhook_signature(
    body: bytes,
    secret: str | bytes,
    signature: str,
    *,
    prefix: str = "sha256=",
) -> bool:
    """Verify a lowercase hex HMAC-SHA256 value over the exact request bytes.

    Pass the signature value supplied by the deployment's configured header.
    Comparison is constant-time; malformed encodings fail closed.
    """
    key = secret.encode("utf-8") if isinstance(secret, str) else secret
    expected = prefix + hmac.new(key, body, hashlib.sha256).hexdigest()
    try:
        return hmac.compare_digest(expected, signature)
    except TypeError:
        return False


class _ClientMethods:
    def _event(self, data: Mapping[str, Any]) -> Event:
        return Event.from_dict(data)

    def _path(self, event_id: str, suffix: str = "") -> str:
        return f"/v1/events/{quote(event_id, safe='')}{suffix}"

    def _send_payload(
        self,
        event_type: str,
        payload: Mapping[str, Any],
        idempotency_key: str | None,
        request_id: str | None,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        headers = {}
        if idempotency_key is not None:
            if not idempotency_key.strip():
                raise ValueError("idempotency_key must not be blank")
            headers["Idempotency-Key"] = idempotency_key
        if request_id is not None:
            headers["X-Request-ID"] = request_id
        return {"event_type": event_type, "payload": dict(payload)}, headers


class RelayGridClient(_ClientMethods):
    """Blocking Arealis client. Use it as a context manager to close sockets."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        timeout: float | httpx.Timeout = 10.0,
        max_retries: int = 2,
        max_retry_after: float = 30.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        _validate_retry_settings(max_retries, max_retry_after)
        headers = {"X-API-Key": api_key} if api_key else {}
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=timeout,
            transport=transport,
        )
        self._max_retries = max_retries
        self._max_retry_after = max_retry_after
        self._sleep = sleep

    def __enter__(self) -> RelayGridClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        safe_retry: bool = False,
        timeout: Timeout = None,
        **kwargs: Any,
    ) -> httpx.Response:
        attempts = self._max_retries if safe_retry else 0
        for index in range(attempts + 1):
            response = self._client.request(method, path, timeout=timeout, **kwargs)
            if response.status_code < 400:
                return response
            if response.status_code in (429, 500, 502, 503, 504) and index < attempts:
                self._sleep(_retry_after(response, self._max_retry_after, index))
                continue
            raise _parse_error(response)

    def send_event(
        self,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        request_id: str | None = None,
        timeout: Timeout = None,
    ) -> SendEventResult:
        body, headers = self._send_payload(
            event_type, payload, idempotency_key, request_id
        )
        response = self._request(
            "POST",
            "/v1/events",
            json=body,
            headers=headers,
            safe_retry=idempotency_key is not None,
            timeout=timeout,
        )
        response_id = response.headers.get("X-Request-ID")
        return SendEventResult(
            self._event(response.json()), response.status_code == 200, response_id
        )

    def get_event(self, event_id: str, *, timeout: Timeout = None) -> Event:
        response = self._request(
            "GET", self._path(event_id), safe_retry=True, timeout=timeout
        )
        return self._event(response.json())

    def list_events(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        event_type: str | None = None,
        q: str | None = None,
        timeout: Timeout = None,
    ) -> EventPage:
        params = {
            key: value
            for key, value in {
                "limit": limit,
                "offset": offset,
                "status": status,
                "event_type": event_type,
                "q": q,
            }.items()
            if value is not None
        }
        data = self._request(
            "GET", "/v1/events", params=params, safe_retry=True, timeout=timeout
        ).json()
        return EventPage(
            tuple(self._event(row) for row in data["items"]),
            int(data["total"]),
            int(data["limit"]),
            int(data["offset"]),
        )

    def list_attempts(
        self, event_id: str, *, timeout: Timeout = None
    ) -> tuple[Attempt, ...]:
        data = self._request(
            "GET", self._path(event_id, "/attempts"), safe_retry=True, timeout=timeout
        ).json()
        return tuple(Attempt.from_dict(row) for row in data)

    def replay_event(self, event_id: str, *, timeout: Timeout = None) -> Event:
        response = self._request(
            "POST", self._path(event_id, "/replay"), timeout=timeout
        )
        return self._event(response.json())


class AsyncRelayGridClient(_ClientMethods):
    """Async Arealis client. Use ``async with`` to close sockets."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        timeout: float | httpx.Timeout = 10.0,
        max_retries: int = 2,
        max_retry_after: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        _validate_retry_settings(max_retries, max_retry_after)
        headers = {"X-API-Key": api_key} if api_key else {}
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers=headers,
            timeout=timeout,
            transport=transport,
        )
        self._max_retries = max_retries
        self._max_retry_after = max_retry_after

    async def __aenter__(self) -> AsyncRelayGridClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        safe_retry: bool = False,
        timeout: Timeout = None,
        **kwargs: Any,
    ) -> httpx.Response:
        attempts = self._max_retries if safe_retry else 0
        for index in range(attempts + 1):
            response = await self._client.request(
                method, path, timeout=timeout, **kwargs
            )
            if response.status_code < 400:
                return response
            if response.status_code in (429, 500, 502, 503, 504) and index < attempts:
                await asyncio.sleep(
                    _retry_after(response, self._max_retry_after, index)
                )
                continue
            raise _parse_error(response)

    async def send_event(
        self,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        idempotency_key: str | None = None,
        request_id: str | None = None,
        timeout: Timeout = None,
    ) -> SendEventResult:
        body, headers = self._send_payload(
            event_type, payload, idempotency_key, request_id
        )
        response = await self._request(
            "POST",
            "/v1/events",
            json=body,
            headers=headers,
            safe_retry=idempotency_key is not None,
            timeout=timeout,
        )
        return SendEventResult(
            self._event(response.json()),
            response.status_code == 200,
            response.headers.get("X-Request-ID"),
        )

    async def get_event(self, event_id: str, *, timeout: Timeout = None) -> Event:
        response = await self._request(
            "GET", self._path(event_id), safe_retry=True, timeout=timeout
        )
        return self._event(response.json())

    async def list_events(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        event_type: str | None = None,
        q: str | None = None,
        timeout: Timeout = None,
    ) -> EventPage:
        params = {
            key: value
            for key, value in {
                "limit": limit,
                "offset": offset,
                "status": status,
                "event_type": event_type,
                "q": q,
            }.items()
            if value is not None
        }
        data = (
            await self._request(
                "GET", "/v1/events", params=params, safe_retry=True, timeout=timeout
            )
        ).json()
        return EventPage(
            tuple(self._event(row) for row in data["items"]),
            int(data["total"]),
            int(data["limit"]),
            int(data["offset"]),
        )

    async def list_attempts(
        self, event_id: str, *, timeout: Timeout = None
    ) -> tuple[Attempt, ...]:
        data = (
            await self._request(
                "GET",
                self._path(event_id, "/attempts"),
                safe_retry=True,
                timeout=timeout,
            )
        ).json()
        return tuple(Attempt.from_dict(row) for row in data)

    async def replay_event(self, event_id: str, *, timeout: Timeout = None) -> Event:
        response = await self._request(
            "POST", self._path(event_id, "/replay"), timeout=timeout
        )
        return self._event(response.json())
