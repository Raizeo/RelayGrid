"""Shared query-parameter validation and normalization helpers."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException


def normalize_utc_timestamp(value: datetime | None, field_name: str) -> datetime | None:
    """Require timezone-aware timestamps and normalize them to UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "type": "value_error",
                    "loc": ["query", field_name],
                    "msg": "Timezone-aware timestamp required",
                }
            ],
        )
    return value.astimezone(timezone.utc)
