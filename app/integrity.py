"""Canonical JSON and SHA-256 digests of event payloads."""

import hashlib
import json
from decimal import Decimal
from typing import Any


def canonical_payload(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _as_stored(value: Any) -> Any:
    """Write numbers the way they come back from PostgreSQL JSONB.

    JSONB keeps numbers as ``numeric``: a float written with a positive exponent
    (``1e+20``) comes back as an integer, and ``-0.0`` comes back as ``0.0``.
    Without this an untouched row would look like it had been changed.
    """
    if isinstance(value, dict):
        return {key: _as_stored(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_as_stored(item) for item in value]
    if isinstance(value, float):
        if "e+" in repr(value):
            return int(Decimal(repr(value)))
        if value == 0:
            return 0.0
    return value


def payload_sha256(payload: Any) -> str:
    """64 lowercase hex characters over the canonical JSON of ``payload``."""
    return hashlib.sha256(canonical_payload(_as_stored(payload)).encode("utf-8")).hexdigest()


def verify_payload(payload: Any, digest: str | None) -> bool | None:
    """``None`` when there is no stored digest to compare with (older rows)."""
    if digest is None:
        return None
    return payload_sha256(payload) == digest
