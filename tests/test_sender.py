"""Exercise the sender CLI and local webhook receiver."""

import json
import runpy
import threading
from http.server import ThreadingHTTPServer

import httpx
import pytest

import app.sender.main as sender


# Existing backward-compatibility tests


@pytest.mark.parametrize(
    "configured_url,api_key,expected_url",
    [
        (None, None, "http://127.0.0.1:8001/v1/events"),
        (
            "https://relaygrid.invalid/ingest",
            "fixture-key",
            "https://relaygrid.invalid/ingest",
        ),
        ("https://relaygrid.invalid/ingest", "", "https://relaygrid.invalid/ingest"),
    ],
)
def test_example_sender_success(
    monkeypatch, capsys, configured_url, api_key, expected_url
):
    monkeypatch.delenv("RELAYGRID_INGEST_URL", raising=False)
    monkeypatch.delenv("RELAYGRID_API_KEY", raising=False)

    if configured_url is not None:
        monkeypatch.setenv("RELAYGRID_INGEST_URL", configured_url)
    if api_key is not None:
        monkeypatch.setenv("RELAYGRID_API_KEY", api_key)

    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(202, json={"id": "fixture-event", "status": "pending"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(httpx, "post", client.post)
        runpy.run_module("app.sender.main", run_name="__main__")

    (request,) = requests

    assert request.method == "POST"
    assert str(request.url) == expected_url
    assert json.loads(request.content) == {
        "event_type": "payment.succeeded",
        "payload": {
            "payment_id": "pay_456",
            "amount": 1500,
            "currency": "INR",
        },
    }
    assert request.headers["Idempotency-Key"] == "example-payment-pay_456"
    assert request.headers.get("X-API-Key") == (api_key or None)
    assert capsys.readouterr().out == "Event accepted: fixture-event (pending)\n"


@pytest.mark.parametrize("status_code", [401, 503])
def test_example_sender_reports_rejected_response(monkeypatch, capsys, status_code):
    monkeypatch.setenv("RELAYGRID_INGEST_URL", "https://relaygrid.invalid/ingest")
    monkeypatch.delenv("RELAYGRID_API_KEY", raising=False)

    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(status_code, json={"detail": "rejected"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(httpx, "post", client.post)
        runpy.run_module("app.sender.main", run_name="__main__")

    assert len(requests) == 1
    output = capsys.readouterr().out
    assert output.startswith("Event submission failed:")
    assert str(status_code) in output
    assert "Event accepted" not in output


# CLI tests


def test_send_cli_parses_arguments():
    args = sender.build_parser().parse_args(
        [
            "send",
            "--event-type",
            "payment.succeeded",
            "--count",
            "3",
            "--schema-id",
            "payments",
            "--schema-version",
            "2",
            "--payload",
            '{"amount": 1500}',
        ]
    )

    assert args.command == "send"
    assert args.event_type == "payment.succeeded"
    assert args.count == 3
    assert args.schema_id == "payments"
    assert args.schema_version == 2
    assert args.payload == '{"amount": 1500}'


def test_send_cli_rejects_count_above_limit():
    with pytest.raises(SystemExit) as error:
        sender.build_parser().parse_args(["send", "--count", "101"])

    assert error.value.code == 2


def test_send_cli_rejects_invalid_json(monkeypatch, capsys):
    def unexpected_request(*args, **kwargs):
        pytest.fail("HTTP request should not be sent for invalid JSON")

    monkeypatch.setattr(sender.httpx, "post", unexpected_request)

    result = sender.main(["send", "--payload", "{invalid-json}"])

    assert result == 2
    assert "Invalid payload:" in capsys.readouterr().err


def test_send_cli_accepts_payload_from_file(tmp_path):
    payload_file = tmp_path / "payload.json"
    payload_file.write_text('{"amount": 1500}', encoding="utf-8")

    assert sender.load_payload(f"@{payload_file}") == {"amount": 1500}


# Sender response handling tests


@pytest.mark.parametrize(
    "status_code,expected_outcome",
    [
        (202, "accepted"),
        (200, "duplicate"),
        (409, "error"),
        (429, "error"),
        (500, "error"),
    ],
)
def test_send_events_classifies_http_responses(
    monkeypatch, capsys, status_code, expected_outcome
):
    monkeypatch.setattr(sender, "API_KEY", None)

    def handle(*args, **kwargs):
        return httpx.Response(
            status_code,
            json={"id": "fixture-event", "status": "pending"},
        )

    monkeypatch.setattr(sender.httpx, "post", handle)

    args = sender.build_parser().parse_args(["send", "--count", "1"])
    result = sender.send_events(args)

    output = capsys.readouterr().out

    assert expected_outcome in output
    assert f"HTTP {status_code}" in output
    assert "fixture-event" in output

    if expected_outcome == "error":
        assert result == 1
        assert "1 errors" in output
    elif expected_outcome == "duplicate":
        assert result == 0
        assert "1 duplicates" in output
    else:
        assert result == 0
        assert "1 accepted" in output


# Signature verification tests


def test_valid_signature_is_verified():
    body = b'{"event_type":"payment.succeeded"}'
    secret = "test-signing-secret"

    signature = sender.signature_for_body(body, secret)

    assert sender.verify_signature(body, signature, secret) is True


def test_tampered_signature_is_rejected():
    body = b'{"event_type":"payment.succeeded"}'
    secret = "test-signing-secret"

    signature = sender.signature_for_body(body, secret)
    tampered_body = b'{"event_type":"payment.failed"}'

    assert sender.verify_signature(tampered_body, signature, secret) is False


def test_invalid_signature_format_is_rejected():
    body = b'{"event_type":"payment.succeeded"}'

    assert sender.verify_signature(body, "invalid-signature", "secret") is False


# Local receiver integration tests


def test_receiver_verifies_signature_and_redacts_secrets(capsys):
    secret = "private-signing-secret"
    api_key = "private-api-key"
    authorization = "Bearer private-authorization-token"

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        sender.make_receiver_handler(secret, 200, 0),
    )

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    url = f"http://127.0.0.1:{server.server_port}/v1/events"

    try:
        body = json.dumps(
            {
                "id": "fixture-event",
                "event_type": "payment.succeeded",
            },
            separators=(",", ":"),
        ).encode("utf-8")

        signature = sender.signature_for_body(body, secret)

        headers = {
            "Content-Type": "application/json",
            sender.SIGNATURE_HEADER: signature,
            "X-API-Key": api_key,
            "Authorization": authorization,
        }

        valid_response = httpx.post(url, content=body, headers=headers)

        assert valid_response.status_code == 200
        assert valid_response.json()["received"] is True

        tampered_body = body.replace(
            b"payment.succeeded",
            b"payment.failed",
        )

        tampered_response = httpx.post(
            url,
            content=tampered_body,
            headers=headers,
        )

        assert tampered_response.status_code == 401
        assert tampered_response.json()["error"] == "invalid_signature"

    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    output = capsys.readouterr().out

    assert "fixture-event" in output
    assert "payment.succeeded" in output
    assert "private-signing-secret" not in output
    assert api_key not in output
    assert authorization not in output
    assert signature not in output
