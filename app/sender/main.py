"""Local sender and webhook receiver utilities for RelayGrid."""

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx


INGEST_URL = os.getenv("RELAYGRID_INGEST_URL", "http://127.0.0.1:8001/v1/events")
API_KEY = os.getenv("RELAYGRID_API_KEY")

DEFAULT_PAYLOAD = {
    "payment_id": "pay_456",
    "amount": 1500,
    "currency": "INR",
}
SIGNATURE_HEADER = "X-RelayGrid-Signature-V1"
MAX_REQUEST_BYTES = 1_048_576


def send_payment_webhook() -> None:
    """Run the original example sender (kept for backward compatibility)."""
    event = {
        "event_type": "payment.succeeded",
        "payload": {
            "payment_id": "pay_456",
            "amount": 1500,
            "currency": "INR",
        },
    }
    headers = {"Idempotency-Key": "example-payment-pay_456"}
    if API_KEY:
        headers["X-API-Key"] = API_KEY

    try:
        response = httpx.post(INGEST_URL, json=event, headers=headers, timeout=10.0)
        response.raise_for_status()
    except httpx.HTTPError as error:
        print(f"Event submission failed: {error}")
        return

    result = response.json()
    print(f"Event accepted: {result['id']} ({result['status']})")


def positive_integer(value: str) -> int:
    """Parse a positive integer for CLI options."""
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error

    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def bounded_count(value: str) -> int:
    """Parse a submission count between 1 and 100."""
    number = positive_integer(value)
    if number > 100:
        raise argparse.ArgumentTypeError("must not exceed 100")
    return number


def non_negative_integer(value: str) -> int:
    """Parse a non-negative integer."""
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error

    if number < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return number


def reject_nonstandard_constant(value: str) -> None:
    """Reject NaN and Infinity, which are not valid JSON values."""
    raise ValueError(f"{value} is not a valid JSON value")


def load_payload(value: str) -> dict:
    """Load a JSON object from an inline string or an @file path."""
    if value.startswith("@"):
        path = value[1:]
        if not path:
            raise ValueError("provide a file path after @")

        with open(path, encoding="utf-8") as payload_file:
            raw_payload = payload_file.read()
    else:
        raw_payload = value

    payload = json.loads(
        raw_payload,
        parse_constant=reject_nonstandard_constant,
    )

    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")

    return payload


def send_events(args: argparse.Namespace) -> int:
    """Submit one or more events to the RelayGrid ingestion API."""
    try:
        payload = load_payload(args.payload)
    except (OSError, UnicodeError, ValueError) as error:
        print(f"Invalid payload: {error}", file=sys.stderr)
        return 2

    event = {
        "event_type": args.event_type,
        "payload": payload,
    }

    if args.schema_id:
        event["schema_id"] = args.schema_id

    if args.schema_version is not None:
        event["schema_version"] = args.schema_version

    headers = {}

    if args.idempotency_key:
        headers["Idempotency-Key"] = args.idempotency_key

    if API_KEY:
        headers["X-API-Key"] = API_KEY

    accepted = 0
    duplicates = 0
    errors = 0

    for index in range(1, args.count + 1):
        try:
            response = httpx.post(
                args.url,
                json=event,
                headers=headers,
                timeout=10.0,
            )
        except httpx.HTTPError as error:
            errors += 1
            print(
                f"Request {index}/{args.count}: request failed "
                f"({type(error).__name__})"
            )
            continue

        try:
            result = response.json()
        except ValueError:
            result = {}

        if not isinstance(result, dict):
            result = {}

        event_id = result.get("id")
        event_status = str(result.get("status", "")).lower()

        if response.status_code == 202:
            accepted += 1
            outcome = "accepted"
        elif response.status_code == 200:
            duplicates += 1
            outcome = "duplicate"
        else:
            errors += 1
            outcome = "error"

        details = f" - event {event_id!r}" if event_id else ""
        status_details = f" ({event_status})" if event_status else ""

        print(
            f"Request {index}/{args.count}: HTTP {response.status_code} "
            f"{outcome}{details}{status_details}"
        )

    print(
        f"Summary: {accepted} accepted, "
        f"{duplicates} duplicates, {errors} errors"
    )

    return 1 if errors else 0


def signature_for_body(body: bytes, secret: str) -> str:
    """Generate the RelayGrid V1 HMAC-SHA256 signature."""
    digest = hmac.new(
        secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()

    return f"sha256={digest}"


def verify_signature(body: bytes, signature: str, secret: str) -> bool:
    """Verify a RelayGrid V1 signature using constant-time comparison."""
    if not re.fullmatch(r"sha256=[0-9a-f]{64}", signature):
        return False

    expected = signature_for_body(body, secret)
    return hmac.compare_digest(expected, signature)


def make_receiver_handler(
    secret: str | None,
    response_status: int,
    delay_ms: int,
) -> type[BaseHTTPRequestHandler]:
    """Create a request handler configured for the local receiver."""

    class ReceiverHandler(BaseHTTPRequestHandler):
        def log_message(self, format_string: str, *args: object) -> None:
            """Suppress default request logging, which may expose data."""
            return

        def send_json(self, status: int, data: dict) -> None:
            response_body = json.dumps(data).encode("utf-8")

            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)

        def do_POST(self) -> None:
            raw_length = self.headers.get("Content-Length", "0")

            try:
                content_length = int(raw_length)
            except ValueError:
                self.send_json(
                    400,
                    {"received": False, "error": "invalid_length"},
                )
                return

            if content_length < 0 or content_length > MAX_REQUEST_BYTES:
                self.send_json(
                    413,
                    {"received": False, "error": "invalid_body_size"},
                )
                return

            body = self.rfile.read(content_length)

            if len(body) != content_length:
                self.send_json(
                    400,
                    {"received": False, "error": "incomplete_body"},
                )
                return

            if secret is not None:
                supplied_signature = self.headers.get(SIGNATURE_HEADER, "")

                if not verify_signature(body, supplied_signature, secret):
                    self.send_json(
                        401,
                        {"received": False, "error": "invalid_signature"},
                    )
                    print(
                        "Rejected request: invalid or missing signature",
                        flush=True,
                    )
                    return

            try:
                event = json.loads(
                    body,
                    parse_constant=reject_nonstandard_constant,
                )
            except (UnicodeDecodeError, ValueError):
                self.send_json(
                    400,
                    {"received": False, "error": "invalid_json"},
                )
                return

            if not isinstance(event, dict):
                self.send_json(
                    400,
                    {"received": False, "error": "invalid_event"},
                )
                return

            event_id = event.get("id", "unknown")
            event_type = event.get("event_type", "unknown")

            # JSON encoding prevents untrusted values from injecting log lines.
            safe_event_id = json.dumps(event_id, ensure_ascii=True)
            safe_event_type = json.dumps(event_type, ensure_ascii=True)

            # Only log a small allowlist of non-secret headers.
            safe_headers = {
                name: self.headers[name]
                for name in ("Content-Type", "User-Agent", "X-Request-ID")
                if self.headers.get(name) is not None
            }

            print(
                f"Received event: id={safe_event_id}, "
                f"event_type={safe_event_type}",
                flush=True,
            )
            print(
                f"Headers: {json.dumps(safe_headers)}",
                flush=True,
            )

            if delay_ms:
                time.sleep(delay_ms / 1000)

            self.send_json(
                response_status,
                {
                    "received": True,
                    "event_id": event_id,
                    "event_type": event_type,
                },
            )

    return ReceiverHandler


def run_receiver(args: argparse.Namespace) -> int:
    """Start the local webhook receiver."""
    loopback_hosts = {"127.0.0.1", "localhost", "::1"}

    if args.host not in loopback_hosts and not args.allow_non_loopback:
        print(
            "Refusing non-loopback binding. Use --allow-non-loopback "
            "only when you intentionally need network access.",
            file=sys.stderr,
        )
        return 2

    secret = args.secret or os.getenv("DELIVERY_SIGNING_SECRET")
    handler = make_receiver_handler(secret, args.status, args.delay_ms)

    try:
        server = ThreadingHTTPServer((args.host, args.port), handler)
    except OSError as error:
        print(
            f"Could not start receiver: {type(error).__name__}",
            file=sys.stderr,
        )
        return 1

    print(
        f"Webhook receiver listening on {args.host}:{args.port}",
        flush=True,
    )
    print(
        "Signature verification: "
        + ("enabled" if secret else "disabled (no secret configured)"),
        flush=True,
    )
    print("Press Ctrl+C to stop.", flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping webhook receiver.", flush=True)
    finally:
        server.server_close()

    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser and its subcommands."""
    parser = argparse.ArgumentParser(
        description="Send test events to RelayGrid or run a local webhook receiver."
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    send_parser = subparsers.add_parser(
        "send",
        help="send test events to the RelayGrid ingestion API",
    )
    send_parser.add_argument("--url", default=INGEST_URL)
    send_parser.add_argument("--event-type", default="payment.succeeded")
    send_parser.add_argument(
        "--payload",
        default=json.dumps(DEFAULT_PAYLOAD),
        help="JSON object or @path-to-JSON-file",
    )
    send_parser.add_argument("--idempotency-key")
    send_parser.add_argument("--schema-id")
    send_parser.add_argument("--schema-version", type=positive_integer)
    send_parser.add_argument("--count", type=bounded_count, default=1)
    send_parser.set_defaults(handler=send_events)

    receiver_parser = subparsers.add_parser(
        "verify-receiver",
        help="run a local receiver to inspect and verify webhook deliveries",
    )
    receiver_parser.add_argument("--host", default="127.0.0.1")
    receiver_parser.add_argument("--port", type=int, default=9001)
    receiver_parser.add_argument("--secret")
    receiver_parser.add_argument(
        "--status",
        type=int,
        choices=(200, 429, 500),
        default=200,
    )
    receiver_parser.add_argument(
        "--delay-ms",
        type=non_negative_integer,
        default=0,
    )
    receiver_parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="explicitly allow binding to a non-loopback interface",
    )
    receiver_parser.set_defaults(handler=run_receiver)

    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI, retaining the original no-argument example behavior."""
    arguments = sys.argv[1:] if argv is None else argv

    if not arguments:
        send_payment_webhook()
        return 0

    parser = build_parser()
    args = parser.parse_args(arguments)

    if args.command == "verify-receiver" and not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")

    return args.handler(args)


if __name__ == "__main__":
    if sys.argv[1:2] and (
        sys.argv[1] in {"send", "verify-receiver", "-h", "--help"}
    ):
        raise SystemExit(main())

    send_payment_webhook()
