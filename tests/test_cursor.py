import logging

import pytest
from fastapi import HTTPException

from app.receiver import cursor as cursor_codec
from app.receiver.cursor import (
    CursorError,
    MAX_CURSOR_BYTES,
    decode_cursor,
    decode_request_cursor,
    encode_cursor,
    resolve_cursor_signing_key,
)


FILTERS = {
    "status": "pending",
    "event_type": "order.created",
    "q": None,
    "created_after": None,
    "created_before": None,
}
LAST = {
    "created_at": "2027-01-01T12:00:00+00:00",
    "id": "00000000-0000-0000-0000-000000000001",
}


def _flip_char(value: str, index: int = 0) -> str:
    replacement = "A" if value[index] != "A" else "B"
    return value[:index] + replacement + value[index + 1 :]


def test_encode_and_decode_round_trip_versioned_payload_and_extra():
    token = encode_cursor(
        endpoint="events",
        sort="newest",
        filters=FILTERS,
        last=LAST,
        extra={"snapshot_at": "2027-01-01T12:00:00+00:00"},
        secret="test-signing-secret",
    )

    assert token.count(".") == 1
    assert "test-signing-secret" not in token
    payload = decode_cursor(
        token,
        endpoint="events",
        expected_sort="newest",
        expected_filters=FILTERS,
        secret="test-signing-secret",
    )
    assert payload == {
        "v": 1,
        "endpoint": "events",
        "sort": "newest",
        "filters": FILTERS,
        "last": LAST,
        "snapshot_at": "2027-01-01T12:00:00+00:00",
    }


def test_payload_and_signature_tampering_are_rejected():
    token = encode_cursor(
        endpoint="events",
        sort="newest",
        filters=FILTERS,
        last=LAST,
        secret="test-signing-secret",
    )
    payload_part, signature_part = token.split(".")
    tampered_tokens = [
        _flip_char(payload_part, len(payload_part) // 2) + "." + signature_part,
        payload_part + "." + _flip_char(signature_part),
        token + "x",
        payload_part,
        "not-a-cursor",
    ]

    for tampered in tampered_tokens:
        with pytest.raises(CursorError):
            decode_cursor(
                tampered,
                endpoint="events",
                expected_sort="newest",
                expected_filters=FILTERS,
                secret="test-signing-secret",
            )


def test_unsigned_payload_reusing_signature_is_rejected():
    token = encode_cursor(
        endpoint="events",
        sort="newest",
        filters=FILTERS,
        last=LAST,
        secret="test-signing-secret",
    )
    payload_part, signature_part = token.split(".")
    decoded = decode_cursor(
        token,
        endpoint="events",
        secret="test-signing-secret",
    )
    decoded["last"]["id"] = "00000000-0000-0000-0000-000000000002"
    forged_payload = cursor_codec._b64encode(
        cursor_codec.json.dumps(decoded, sort_keys=True, separators=(",", ":")).encode()
    )
    forged = f"{forged_payload}.{signature_part}"

    assert forged != token
    with pytest.raises(CursorError):
        decode_cursor(forged, endpoint="events", secret="test-signing-secret")


def test_cross_endpoint_replay_is_rejected():
    events_token = encode_cursor(
        endpoint="events",
        sort="newest",
        filters=FILTERS,
        last=LAST,
        secret="test-signing-secret",
    )
    attempts_token = encode_cursor(
        endpoint="attempts",
        sort="started_at_desc",
        filters={"status": None},
        last={
            "started_at": "2027-01-01T12:00:00+00:00",
            "attempt_number": 1,
            "id": "00000000-0000-0000-0000-000000000001",
        },
        secret="test-signing-secret",
    )

    with pytest.raises(CursorError):
        decode_cursor(events_token, endpoint="attempts", secret="test-signing-secret")
    with pytest.raises(CursorError):
        decode_cursor(attempts_token, endpoint="events", secret="test-signing-secret")


def test_changed_sort_or_filters_are_rejected():
    token = encode_cursor(
        endpoint="events",
        sort="newest",
        filters=FILTERS,
        last=LAST,
        secret="test-signing-secret",
    )

    with pytest.raises(CursorError, match="sort"):
        decode_cursor(
            token,
            endpoint="events",
            expected_sort="oldest",
            expected_filters=FILTERS,
            secret="test-signing-secret",
        )
    with pytest.raises(CursorError, match="filters"):
        decode_cursor(
            token,
            endpoint="events",
            expected_sort="newest",
            expected_filters={**FILTERS, "status": "delivered"},
            secret="test-signing-secret",
        )


@pytest.mark.parametrize(
    "token",
    [
        "a" * (MAX_CURSOR_BYTES + 1),
        "é" * (MAX_CURSOR_BYTES // 2 + 1),
    ],
)
def test_oversized_tokens_are_rejected_before_verification(token, monkeypatch):
    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("key resolution must not run for oversized cursors")

    monkeypatch.setattr(cursor_codec, "get_cursor_signing_key", fail_if_called)
    with pytest.raises(CursorError, match="Invalid cursor"):
        decode_cursor(token, endpoint="events")


def test_encoded_cursor_must_fit_within_size_cap():
    with pytest.raises(CursorError, match="maximum size"):
        encode_cursor(
            endpoint="events",
            sort="newest",
            filters={"q": "x" * MAX_CURSOR_BYTES},
            last=LAST,
            secret="test-signing-secret",
        )


def test_decode_request_cursor_translates_errors_to_422():
    assert decode_request_cursor(None, endpoint="events") is None
    with pytest.raises(HTTPException) as exc_info:
        decode_request_cursor("not-a-cursor", endpoint="events")
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == [
        {
            "type": "value_error",
            "loc": ["query", "cursor"],
            "msg": "Invalid cursor",
        }
    ]


def test_resolve_signing_key_prefers_explicit_secret_and_derives_from_api_key():
    explicit = resolve_cursor_signing_key(
        cursor_signing_secret="explicit-secret",
        api_key="api-key",
        auth_disabled=True,
    )
    assert explicit == b"explicit-secret"

    derived_a = resolve_cursor_signing_key(api_key="api-key")
    derived_b = resolve_cursor_signing_key(api_key="api-key")
    derived_other = resolve_cursor_signing_key(api_key="other-api-key")
    assert derived_a == derived_b
    assert derived_a != derived_other
    assert derived_a != b"api-key"
    assert len(derived_a) == 32

    assert resolve_cursor_signing_key(cursor_signing_secret="  ", api_key="api-key") == derived_a


def test_ephemeral_key_is_stable_per_process_and_warns_once(monkeypatch, caplog):
    monkeypatch.setattr(cursor_codec, "_ephemeral_key", None)
    monkeypatch.setattr(cursor_codec, "_ephemeral_warning_emitted", False)

    with caplog.at_level(logging.WARNING, logger="relaygrid.api"):
        first = resolve_cursor_signing_key(auth_disabled=True)
        second = resolve_cursor_signing_key(auth_disabled=True)

    assert len(first) == 32
    assert first == second
    assert caplog.text.count("cursor_signing_ephemeral_key_generated") == 1


def test_missing_signing_key_configuration_raises_instead_of_using_static_secret():
    with pytest.raises(CursorError, match="not configured"):
        resolve_cursor_signing_key()
    with pytest.raises(CursorError, match="not configured"):
        resolve_cursor_signing_key(cursor_signing_secret="   ", api_key="   ")


def test_secret_rotation_invalidates_existing_cursors():
    token = encode_cursor(
        endpoint="events",
        sort="newest",
        filters=FILTERS,
        last=LAST,
        secret="old-signing-secret",
    )

    assert decode_cursor(
        token,
        endpoint="events",
        secret="old-signing-secret",
    )["v"] == 1
    with pytest.raises(CursorError, match="Invalid cursor"):
        decode_cursor(token, endpoint="events", secret="new-signing-secret")
