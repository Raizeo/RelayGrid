"""Bounded error categories for persisted webhook delivery failures."""

from __future__ import annotations

import socket
import ssl
from collections.abc import Iterator
from enum import StrEnum

import httpx


class DeliveryErrorCode(StrEnum):
    HTTP_3XX_REDIRECT = "http_3xx_redirect"
    HTTP_408_TIMEOUT = "http_408_timeout"
    HTTP_425_TOO_EARLY = "http_425_too_early"
    HTTP_429_RATE_LIMITED = "http_429_rate_limited"
    HTTP_4XX_CLIENT = "http_4xx_client"
    HTTP_5XX_SERVER = "http_5xx_server"
    CONNECT_TIMEOUT = "connect_timeout"
    READ_TIMEOUT = "read_timeout"
    CONNECT_ERROR = "connect_error"
    DNS_ERROR = "dns_error"
    TLS_ERROR = "tls_error"
    NETWORK_ERROR = "network_error"
    LEASE_EXPIRED = "lease_expired"
    MAX_ATTEMPTS_EXHAUSTED = "max_attempts_exhausted"


def _exception_chain(error: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def classify_delivery_failure(
    *, status_code: int | None = None, error: BaseException | None = None
) -> DeliveryErrorCode | None:
    """Map an HTTP result or transport exception to a fixed, safe category.

    Write and pool timeouts share ``network_error`` because the public category
    set only distinguishes connection and response-read timeouts.
    """
    if status_code is not None:
        if 200 <= status_code < 300:
            return None
        if 300 <= status_code < 400:
            return DeliveryErrorCode.HTTP_3XX_REDIRECT
        if status_code == 408:
            return DeliveryErrorCode.HTTP_408_TIMEOUT
        if status_code == 425:
            return DeliveryErrorCode.HTTP_425_TOO_EARLY
        if status_code == 429:
            return DeliveryErrorCode.HTTP_429_RATE_LIMITED
        if 400 <= status_code < 500:
            return DeliveryErrorCode.HTTP_4XX_CLIENT
        if 500 <= status_code < 600:
            return DeliveryErrorCode.HTTP_5XX_SERVER
        return DeliveryErrorCode.NETWORK_ERROR

    if error is None:
        return None

    chain = tuple(_exception_chain(error))
    if any(isinstance(cause, ssl.SSLError) for cause in chain):
        return DeliveryErrorCode.TLS_ERROR
    if any(isinstance(cause, socket.gaierror) for cause in chain):
        return DeliveryErrorCode.DNS_ERROR
    if isinstance(error, httpx.ConnectTimeout):
        return DeliveryErrorCode.CONNECT_TIMEOUT
    if isinstance(error, httpx.ReadTimeout):
        return DeliveryErrorCode.READ_TIMEOUT
    if isinstance(error, httpx.ConnectError):
        return DeliveryErrorCode.CONNECT_ERROR
    if isinstance(error, httpx.RequestError):
        return DeliveryErrorCode.NETWORK_ERROR
    return DeliveryErrorCode.NETWORK_ERROR
