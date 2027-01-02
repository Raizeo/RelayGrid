"""Structured HTML comment markers for idempotent, zero-DB bot state tracking."""

from __future__ import annotations

import re

MARKER_PREFIX = "contributor-bot:v1"
_MARKER_RE = re.compile(r"<!--\s*contributor-bot:v1\s+([^>]+?)\s*-->")
_KV_RE = re.compile(r"([a-z_]+)=([^\s>]+)")


def format_marker(**fields: str | int) -> str:
    """Render an HTML comment marker with deterministic key ordering."""
    parts = [f"{k}={_sanitize(str(v))}" for k, v in sorted(fields.items())]
    return f"<!-- {MARKER_PREFIX} {' '.join(parts)} -->"


def _sanitize(value: str) -> str:
    cleaned = re.sub(r"[\s<>-]+", lambda m: "-" if m.group(0) == "-" else "_", value.strip())
    return cleaned.replace("-->", "")[:120]


def parse_markers(body: str | None) -> list[dict[str, str]]:
    """Extract all bot markers present in a comment body."""
    if not body:
        return []
    found: list[dict[str, str]] = []
    for match in _MARKER_RE.finditer(body):
        raw = match.group(1)
        data = {k: v for k, v in _KV_RE.findall(raw)}
        if data:
            found.append(data)
    return found


def has_marker(comments: list[dict], *, event: str, **expected: str | int) -> bool:
    """Return True if any comment already contains a matching bot marker."""
    wanted = {k: _sanitize(str(v)) for k, v in expected.items()}
    for comment in comments:
        for marker in parse_markers(comment.get("body")):
            if marker.get("event") != event:
                continue
            if all(marker.get(k) == v for k, v in wanted.items()):
                return True
    return False


def find_marker_comment(comments: list[dict], *, event: str, **expected: str | int) -> dict | None:
    """Return the most recent comment carrying a matching bot marker, or None."""
    wanted = {k: _sanitize(str(v)) for k, v in expected.items()}
    for comment in reversed(comments):
        for marker in parse_markers(comment.get("body")):
            if marker.get("event") != event:
                continue
            if all(marker.get(k) == v for k, v in wanted.items()):
                return comment
    return None
