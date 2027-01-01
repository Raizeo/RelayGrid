import json

import httpx
import pytest

from app.delivery.response_headers import (
    ALLOWED_HEADERS,
    MAX_TOTAL_BYTES,
    MAX_VALUE_LENGTH,
    capture_response_headers,
)


def capture(*headers):
    return capture_response_headers(httpx.Response(200, headers=list(headers)))


def test_allowlisted_headers_are_kept_with_lowercase_names():
    captured = capture(
        (b"Content-Type", b"application/json"),
        (b"CONTENT-LENGTH", b"12"),
        (b"Retry-After", b"30"),
        (b"X-Request-ID", b"req-1"),
        (b"Date", b"Fri, 01 Jan 2027 00:00:00 GMT"),
        (b"Server", b"nginx"),
        (b"CF-Ray", b"abc-BOM"),
    )
    assert captured == {
        "content-type": "application/json",
        "content-length": "12",
        "retry-after": "30",
        "x-request-id": "req-1",
        "date": "Fri, 01 Jan 2027 00:00:00 GMT",
        "server": "nginx",
        "cf-ray": "abc-BOM",
    }


@pytest.mark.parametrize(
    "name",
    [
        b"Set-Cookie",
        b"Authorization",
        b"Proxy-Authenticate",
        b"WWW-Authenticate",
        b"X-Api-Token",
        b"X-Custom",
        b"Server\xff",
    ],
)
def test_other_headers_are_dropped(name):
    assert capture((name, b"secret"), (b"Server", b"nginx")) == {"server": "nginx"}
    assert capture((name, b"secret")) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"a\x00b", "ab"),
        (b"a\r\n\tb\x1b\x7fc", "abc"),
        ("a\u0085b".encode(), "ab"),
        (b"a\xff\xfeb", "ab"),
        ("caf\u00e9".encode(), "caf\u00e9"),
        (b"  nginx  ", "nginx"),
    ],
)
def test_values_are_cleaned(raw, expected):
    assert capture((b"Server", raw)) == {"server": expected}


@pytest.mark.parametrize("raw", [b"", b"   ", b"\x00\x01", b"\xff\xfe"])
def test_nothing_left_returns_none(raw):
    assert capture((b"Server", raw)) is None


def test_no_headers_returns_none():
    assert capture() is None


def test_long_value_is_cut():
    assert MAX_VALUE_LENGTH == 256
    assert capture((b"Server", b"a" * 256)) == {"server": "a" * 256}
    assert capture((b"Server", b"a" * 257)) == {"server": "a" * 256}


def test_value_is_cleaned_before_it_is_cut():
    raw = b"\x00\xff" * 300 + b"a" * 255 + b"\x01" + b"bc"
    assert capture((b"Server", raw)) == {"server": "a" * 255 + "b"}


def test_repeated_headers_are_joined_and_cut_together():
    assert capture((b"Server", b"one"), (b"server", b"\x00"), (b"SERVER", b"two")) == {"server": "one, two"}
    joined = capture((b"Server", b"a" * 200), (b"Server", b"b" * 200))
    assert joined == {"server": "a" * 200 + ", " + "b" * 54}


def test_total_size_is_capped_and_a_later_small_header_still_fits():
    assert MAX_TOTAL_BYTES == 2048
    wide = ("\u20ac" * 256).encode()  # 768 bytes of UTF-8
    headers = [(name.encode(), wide) for name in ALLOWED_HEADERS if name != "cf-ray"]
    headers.append((b"cf-ray", b"small"))

    captured = capture(*headers)

    assert captured == {
        "content-type": "\u20ac" * 256,
        "content-length": "\u20ac" * 256,
        "cf-ray": "small",
    }
    assert len(json.dumps(captured, ensure_ascii=False).encode()) <= MAX_TOTAL_BYTES
    # The order the destination sent them in does not change what is kept.
    assert capture(*reversed(headers)) == captured


def test_escaped_characters_count_towards_the_total():
    captured = capture(*[(name.encode(), b'"' * 256) for name in ALLOWED_HEADERS])
    assert list(captured) == ["content-type", "content-length", "retry-after"]
    assert len(json.dumps(captured, ensure_ascii=False).encode()) <= MAX_TOTAL_BYTES


def test_unexpected_input_never_raises():
    assert capture_response_headers(None) is None
