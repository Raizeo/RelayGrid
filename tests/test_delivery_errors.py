import socket
import ssl

import httpx
import pytest

from app.delivery.errors import DeliveryErrorCode, classify_delivery_failure


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (200, None),
        (204, None),
        (302, DeliveryErrorCode.HTTP_3XX_REDIRECT),
        (408, DeliveryErrorCode.HTTP_408_TIMEOUT),
        (425, DeliveryErrorCode.HTTP_425_TOO_EARLY),
        (429, DeliveryErrorCode.HTTP_429_RATE_LIMITED),
        (400, DeliveryErrorCode.HTTP_4XX_CLIENT),
        (499, DeliveryErrorCode.HTTP_4XX_CLIENT),
        (500, DeliveryErrorCode.HTTP_5XX_SERVER),
        (599, DeliveryErrorCode.HTTP_5XX_SERVER),
        (600, DeliveryErrorCode.NETWORK_ERROR),
    ],
)
def test_http_statuses_map_to_bounded_failure_codes(status_code, expected):
    assert classify_delivery_failure(status_code=status_code) == expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ConnectTimeout("sensitive host"), DeliveryErrorCode.CONNECT_TIMEOUT),
        (httpx.ReadTimeout("sensitive payload"), DeliveryErrorCode.READ_TIMEOUT),
        (httpx.WriteTimeout("sensitive host"), DeliveryErrorCode.NETWORK_ERROR),
        (httpx.PoolTimeout("sensitive host"), DeliveryErrorCode.NETWORK_ERROR),
        (httpx.ConnectError("sensitive host"), DeliveryErrorCode.CONNECT_ERROR),
        (httpx.RemoteProtocolError("sensitive payload"), DeliveryErrorCode.NETWORK_ERROR),
        (ssl.SSLError("sensitive certificate details"), DeliveryErrorCode.TLS_ERROR),
        (socket.gaierror("sensitive hostname"), DeliveryErrorCode.DNS_ERROR),
        (ValueError("sensitive policy detail"), DeliveryErrorCode.NETWORK_ERROR),
    ],
)
def test_transport_errors_map_to_bounded_failure_codes(error, expected):
    code = classify_delivery_failure(error=error)

    assert code == expected
    assert "sensitive" not in code.value
    assert "host" not in code.value


def test_connect_error_classifies_nested_tls_and_dns_causes():
    try:
        raise httpx.ConnectError("sensitive TLS details") from ssl.SSLCertVerificationError(
            "sensitive certificate host"
        )
    except httpx.ConnectError as error:
        assert classify_delivery_failure(error=error) == DeliveryErrorCode.TLS_ERROR

    try:
        raise httpx.ConnectError("sensitive DNS details") from socket.gaierror("sensitive hostname")
    except httpx.ConnectError as error:
        assert classify_delivery_failure(error=error) == DeliveryErrorCode.DNS_ERROR


def test_all_codes_are_fixed_bounded_strings():
    assert all(len(code.value) <= 32 and code.value.isascii() for code in DeliveryErrorCode)
