"""The few response headers that are stored with a delivery attempt."""
import json
import unicodedata

import httpx

# Everything else is dropped. When the total is too large, earlier names win.
ALLOWED_HEADERS = (
    "content-type",
    "content-length",
    "retry-after",
    "x-request-id",
    "date",
    "server",
    "cf-ray",
)
MAX_VALUE_LENGTH = 256
MAX_TOTAL_BYTES = 2048


def _clean(raw: bytes) -> str:
    """Drop invalid UTF-8 and control characters. PostgreSQL refuses NUL in jsonb."""
    text = raw.decode("utf-8", errors="ignore")
    return "".join(char for char in text if unicodedata.category(char) != "Cc").strip()


def _json_size(headers: dict[str, str]) -> int:
    return len(json.dumps(headers, ensure_ascii=False).encode("utf-8"))


def capture_response_headers(response: httpx.Response) -> dict[str, str] | None:
    """Return the allowlisted headers, cleaned and bounded, or None. Never raises."""
    try:
        values: dict[bytes, list[str]] = {name.encode("ascii"): [] for name in ALLOWED_HEADERS}
        for raw_name, raw_value in response.headers.raw:
            found = values.get(raw_name.lower())
            if found is not None and (value := _clean(raw_value)):
                found.append(value)

        captured: dict[str, str] = {}
        for name in ALLOWED_HEADERS:
            value = ", ".join(values[name.encode("ascii")])[:MAX_VALUE_LENGTH]
            if value and _json_size({**captured, name: value}) <= MAX_TOTAL_BYTES:
                captured[name] = value
        return captured or None
    except Exception:
        # Diagnostics must never change the outcome of a delivery.
        return None
