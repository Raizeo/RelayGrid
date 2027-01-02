"""Lightweight URL helpers shared by API and worker without importing FastAPI."""

from __future__ import annotations

from urllib.parse import urlsplit


def sanitize_target_origin(url: str) -> str:
    """Return scheme://host[:port] with userinfo, path, query, and fragment stripped."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return "unconfigured"
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{host}{port}"
    except ValueError:
        return "unconfigured"
