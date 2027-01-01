"""HMAC-signed pagination cursor encoding and decoding."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import secrets
from collections.abc import Mapping
from typing import Any

from fastapi import HTTPException

from app.settings import Settings, get_settings

CURSOR_VERSION = 1
MAX_CURSOR_BYTES = 2048
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_KEY_DERIVATION_LABEL = b"relaygrid-cursor-signing-key-v1"

logger = logging.getLogger("relaygrid.api")

_ephemeral_key: bytes | None = None
_ephemeral_warning_emitted = False


class CursorError(ValueError):
    """Raised when a pagination cursor is malformed, oversized, or invalid."""


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    padded = value + "=" * (-len(value) % 4)
    return base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)


def _auth_disabled_from_env() -> bool:
    return os.getenv("RELAYGRID_AUTH_DISABLED", "").strip().lower() in _TRUE_VALUES


def _ephemeral_signing_key() -> bytes:
    global _ephemeral_key, _ephemeral_warning_emitted
    if _ephemeral_key is None:
        _ephemeral_key = secrets.token_bytes(32)
    if not _ephemeral_warning_emitted:
        logger.warning("cursor_signing_ephemeral_key_generated")
        _ephemeral_warning_emitted = True
    return _ephemeral_key


def resolve_cursor_signing_key(
    *,
    cursor_signing_secret: str | None = None,
    api_key: str | None = None,
    auth_disabled: bool = False,
) -> bytes:
    """Resolve the cursor HMAC key without ever using a static fallback."""
    if cursor_signing_secret and cursor_signing_secret.strip():
        return cursor_signing_secret.encode("utf-8")
    if api_key and api_key.strip():
        return hmac.new(
            api_key.encode("utf-8"),
            _KEY_DERIVATION_LABEL,
            hashlib.sha256,
        ).digest()
    if auth_disabled:
        return _ephemeral_signing_key()
    raise CursorError("Cursor signing key is not configured")


def get_cursor_signing_key(settings: Settings | None = None) -> bytes:
    """Resolve the active cursor signing key from environment/settings."""
    if settings is None:
        effective_settings = get_settings()
        configured_secret = os.getenv("CURSOR_SIGNING_SECRET")
        if configured_secret is None:
            configured_secret = effective_settings.api.cursor_signing_secret
        api_key = os.getenv("RELAYGRID_API_KEY")
        if api_key is None:
            api_key = effective_settings.api.api_key
    else:
        configured_secret = settings.api.cursor_signing_secret
        api_key = settings.api.api_key
    return resolve_cursor_signing_key(
        cursor_signing_secret=configured_secret,
        api_key=api_key,
        auth_disabled=_auth_disabled_from_env(),
    )


def _normalize_secret(secret: str | bytes | None) -> bytes:
    if secret is None:
        return get_cursor_signing_key()
    if isinstance(secret, bytes):
        key = secret
    else:
        if not secret.strip():
            raise CursorError("Cursor signing key is not configured")
        key = secret.encode("utf-8")
    if not key:
        raise CursorError("Cursor signing key is not configured")
    return key


def _signing_input(endpoint: str, payload_part: str) -> bytes:
    return (
        f"relaygrid-cursor:v{CURSOR_VERSION}:{endpoint}:".encode("utf-8")
        + payload_part.encode("ascii")
    )


def encode_cursor(
    *,
    endpoint: str,
    sort: str,
    filters: Mapping[str, Any],
    last: Mapping[str, Any],
    extra: Mapping[str, Any] | None = None,
    secret: str | bytes | None = None,
) -> str:
    """Encode and sign a versioned pagination cursor.

    ``extra`` carries optional pass-through fields (for example future snapshot
    metadata) inside the signed payload.
    """
    payload: dict[str, Any] = {
        "v": CURSOR_VERSION,
        "endpoint": endpoint,
        "sort": sort,
        "filters": dict(filters),
        "last": dict(last),
    }
    for key, value in (extra or {}).items():
        if key not in payload:
            payload[key] = value
    raw = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=False,
    ).encode("utf-8")
    payload_part = _b64encode(raw)
    key = _normalize_secret(secret)
    signature = hmac.new(key, _signing_input(endpoint, payload_part), hashlib.sha256).digest()
    token = f"{payload_part}.{_b64encode(signature)}"
    if len(token.encode("utf-8")) > MAX_CURSOR_BYTES:
        raise CursorError("Cursor exceeds maximum size")
    return token


def decode_cursor(
    token: str,
    *,
    endpoint: str,
    expected_sort: str | None = None,
    expected_filters: Mapping[str, Any] | None = None,
    secret: str | bytes | None = None,
) -> dict[str, Any]:
    """Verify and decode a signed pagination cursor."""
    if not isinstance(token, str) or len(token.encode("utf-8")) > MAX_CURSOR_BYTES:
        raise CursorError("Invalid cursor")
    parts = token.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise CursorError("Invalid cursor")
    payload_part, signature_part = parts
    try:
        signing_input = _signing_input(endpoint, payload_part)
        signature_part_bytes = signature_part.encode("ascii")
    except UnicodeEncodeError:
        raise CursorError("Invalid cursor") from None
    key = _normalize_secret(secret)
    expected_signature = _b64encode(
        hmac.new(key, signing_input, hashlib.sha256).digest()
    ).encode("ascii")
    if not hmac.compare_digest(signature_part_bytes, expected_signature):
        raise CursorError("Invalid cursor")
    try:
        payload = json.loads(_b64decode(payload_part))
    except (binascii.Error, ValueError, TypeError, UnicodeError):
        raise CursorError("Invalid cursor") from None
    if (
        not isinstance(payload, dict)
        or payload.get("v") != CURSOR_VERSION
        or payload.get("endpoint") != endpoint
        or not isinstance(payload.get("sort"), str)
        or not isinstance(payload.get("filters"), dict)
        or not isinstance(payload.get("last"), dict)
    ):
        raise CursorError("Invalid cursor")
    if expected_sort is not None and payload["sort"] != expected_sort:
        raise CursorError("Cursor does not match sort")
    if expected_filters is not None and payload["filters"] != dict(expected_filters):
        raise CursorError("Cursor does not match filters")
    return payload


def cursor_http_error(message: str = "Invalid cursor") -> HTTPException:
    """Build the 422 HTTP exception rendered through the standard error envelope."""
    return HTTPException(
        status_code=422,
        detail=[
            {
                "type": "value_error",
                "loc": ["query", "cursor"],
                "msg": message,
            }
        ],
    )


def decode_request_cursor(
    token: str | None,
    *,
    endpoint: str,
    expected_sort: str | None = None,
    expected_filters: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Decode a cursor query parameter, translating failures to HTTP 422."""
    if token is None:
        return None
    try:
        return decode_cursor(
            token,
            endpoint=endpoint,
            expected_sort=expected_sort,
            expected_filters=expected_filters,
        )
    except CursorError as exc:
        raise cursor_http_error(str(exc)) from None
