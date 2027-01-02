"""Timestamped (V2) webhook signatures, and the check a receiver makes."""

from __future__ import annotations

import hashlib
import hmac
import re
import time

TIMESTAMP_HEADER = "X-RelayGrid-Timestamp"
SIGNATURE_V2_HEADER = "X-RelayGrid-Signature-V2"
DEFAULT_TOLERANCE_SECONDS = 300

# One spelling per timestamp: ASCII digits, no sign, spaces or leading zeros.
_TIMESTAMP = re.compile(r"0|[1-9][0-9]{0,11}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _digest(body: bytes, secret: str, timestamp: str) -> str:
    message = timestamp.encode("ascii") + b"." + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def sign_body_v2(body: bytes, secret: str, timestamp: int) -> str:
    """Return the V2 signature header value for a request body sent at timestamp."""
    return f"t={timestamp},v1={_digest(body, secret, str(timestamp))}"


def signature_v2_headers(
    body: bytes, secret: str, timestamp: int | None = None
) -> dict[str, str]:
    """Return both V2 headers. Call it once per attempt, so a retry is signed afresh."""
    sent_at = int(time.time()) if timestamp is None else timestamp
    return {
        TIMESTAMP_HEADER: str(sent_at),
        SIGNATURE_V2_HEADER: sign_body_v2(body, secret, sent_at),
    }


def _parse(header_value: str) -> tuple[str, list[str]] | None:
    """Split ``t=<unix>,v1=<hex>`` into its timestamp and signatures.

    There is exactly one ``t``. There can be several ``v1``, so that a sender can
    sign with two secrets during a rotation. Names that are not known yet are
    skipped, because they never count as a valid signature.
    """
    timestamp: str | None = None
    signatures: list[str] = []
    for part in header_value.split(","):
        name, separator, value = part.partition("=")
        if not name or not separator:
            return None
        if name == "t":
            if timestamp is not None or not _TIMESTAMP.fullmatch(value):
                return None
            timestamp = value
        elif name == "v1":
            if not _DIGEST.fullmatch(value):
                return None
            signatures.append(value)
    if timestamp is None or not signatures:
        return None
    return timestamp, signatures


def verify_signature_v2(
    body: bytes,
    header_value: str | None,
    secret: str,
    *,
    tolerance_seconds: float = DEFAULT_TOLERANCE_SECONDS,
    now: float | None = None,
) -> bool:
    """Whether the header signs exactly these bytes, close enough to now.

    ``body`` is the raw request body and ``now`` is in Unix seconds. Anything
    missing, malformed, too old or too far in the future returns False.
    """
    if not secret:
        # Anybody can sign with an empty key, so this must not look like a check.
        raise ValueError("The signing secret must not be empty")
    parsed = _parse(header_value) if header_value else None
    if parsed is None:
        return False
    timestamp, signatures = parsed
    current = time.time() if now is None else now
    if not abs(current - int(timestamp)) <= tolerance_seconds:
        return False
    expected = _digest(body, secret, timestamp)
    matches = [hmac.compare_digest(expected, signature) for signature in signatures]
    return any(matches)
