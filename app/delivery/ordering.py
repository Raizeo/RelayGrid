"""Ordering-key contract, destination normalization, and head-of-line helpers."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

ORDERING_KEY_MAX_LENGTH = 128
ORDERING_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
DEFAULT_DESTINATION_KEY = "default"
BLOCKING_NON_TERMINAL_STATUSES = ("pending", "processing", "retry_scheduled")

# Documented head-of-line policy for permanently failed predecessors:
#   "block" — a failed predecessor halts later deliveries in the same
#             (destination_key, ordering_key) group until an operator
#             explicitly releases it via POST /v1/events/{id}/release-ordering-block.
#   RelayGrid never silently skips a failed predecessor.
ORDERING_FAILURE_POLICY = "block"


def validate_ordering_key(value: str | None) -> str | None:
    """Validate an optional ordering key without echoing untrusted values in errors."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("ordering_key must be a string or null")
    if not value or value != value.strip():
        raise ValueError("ordering_key must not be empty or have leading/trailing whitespace")
    if len(value) > ORDERING_KEY_MAX_LENGTH:
        raise ValueError(f"ordering_key must be at most {ORDERING_KEY_MAX_LENGTH} characters")
    if not ORDERING_KEY_PATTERN.fullmatch(value):
        raise ValueError(
            "ordering_key must start with an ASCII letter or digit and contain only "
            "ASCII letters, digits, '.', '_', ':', '/', or '-'"
        )
    return value


def destination_key_for_url(url: str | None) -> str:
    """Normalize a delivery URL to scheme://host[:port] with no secrets or path."""
    if not url:
        return DEFAULT_DESTINATION_KEY
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return DEFAULT_DESTINATION_KEY
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{host.lower()}{port}"
    except ValueError:
        return DEFAULT_DESTINATION_KEY


def ordering_group_lock_key(destination_key: str, ordering_key: str) -> str:
    """Return a deterministic advisory-lock key scoped to one ordering group."""
    return f"relaygrid.order:{destination_key}:{ordering_key}"
