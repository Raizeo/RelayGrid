import hashlib
import hmac
import logging
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.db.models import DeliveryAttempt, Event
from app.delivery import signing
from app.delivery.signing import (
    SIGNATURE_V2_HEADER,
    TIMESTAMP_HEADER,
    sign_body_v2,
    signature_v2_headers,
    verify_signature_v2,
)
from app.worker import main as worker

BODY = b'{"id":"00000000-0000-0000-0000-000000000001","event_type":"user.created","payload":{"name":"Asha"}}'
SECRET = "example-secret-not-for-production"
SENT_AT = 1767225600
# From OpenSSL, not from the code under test:
# printf '1767225600.%s' "$BODY" | openssl dgst -sha256 -hmac "$SECRET"
DIGEST = "691cf3fe009d95d2e98d0e571c1059fde2c2a25709aa4d1658068f3fc887f511"
HEADER = f"t={SENT_AT},v1={DIGEST}"
OTHER = "0" * 64


def verify(header=HEADER, body=BODY, secret=SECRET, now=SENT_AT, **options):
    return verify_signature_v2(body, header, secret, now=now, **options)


def test_signature_matches_a_vector_made_with_openssl():
    assert sign_body_v2(BODY, SECRET, SENT_AT) == HEADER
    assert signature_v2_headers(BODY, SECRET, SENT_AT) == {
        "X-RelayGrid-Timestamp": str(SENT_AT),
        "X-RelayGrid-Signature-V2": HEADER,
    }
    assert verify()


def test_body_is_signed_as_bytes():
    body = b"\x00\xff not text, and a dot. \r\n"
    assert verify(sign_body_v2(body, "s\u00e9cret", SENT_AT), body, "s\u00e9cret")


@pytest.mark.parametrize(
    ("offset", "accepted"),
    [(-301, False), (-300, True), (-299, True), (0, True), (299, True), (300, True), (301, False)],
)
def test_tolerance_is_inclusive_for_old_and_future_timestamps(offset, accepted):
    assert verify(now=SENT_AT + offset) is accepted
    assert verify(now=SENT_AT + offset, tolerance_seconds=300) is accepted


def test_tolerance_can_be_changed():
    assert verify(now=SENT_AT + 10, tolerance_seconds=10)
    assert not verify(now=SENT_AT + 11, tolerance_seconds=10)
    assert not verify(now=SENT_AT + 1, tolerance_seconds=0)


def test_now_defaults_to_the_clock(monkeypatch):
    monkeypatch.setattr(signing.time, "time", lambda: SENT_AT + 300.0)
    assert verify_signature_v2(BODY, HEADER, SECRET)
    monkeypatch.setattr(signing.time, "time", lambda: SENT_AT + 300.5)
    assert not verify_signature_v2(BODY, HEADER, SECRET)


def test_tampering_is_rejected():
    assert not verify(body=BODY + b" ")
    assert not verify(body=b"")
    assert not verify(secret="another-secret")
    assert not verify(f"t={SENT_AT},v1={OTHER}")
    # Moving the timestamp into the window breaks the signature.
    later = SENT_AT + 86_400
    assert not verify(now=later)
    assert not verify(f"t={later},v1={DIGEST}", now=later)


def test_a_v1_signature_is_not_a_v2_signature():
    v1 = worker.sign_body(BODY, SECRET)
    assert not verify(v1)
    assert not verify(f"t={SENT_AT},v1={v1.removeprefix('sha256=')}")


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        ",",
        "nonsense",
        f"t={SENT_AT}",
        f"v1={DIGEST}",
        f"t={SENT_AT},v1=",
        f"t={SENT_AT},v1",
        f"t=,v1={DIGEST}",
        f"t={SENT_AT},v1={DIGEST},",
        f"t={SENT_AT},={OTHER},v1={DIGEST}",
        # The same timestamp twice, and two that differ.
        f"t={SENT_AT},t={SENT_AT},v1={DIGEST}",
        f"t={SENT_AT},v1={DIGEST},t=1",
        # Other spellings of the same number, which int() would accept.
        f"t=+{SENT_AT},v1={DIGEST}",
        f"t=0{SENT_AT},v1={DIGEST}",
        f"t={SENT_AT}.0,v1={DIGEST}",
        f"t= {SENT_AT},v1={DIGEST}",
        f"t={SENT_AT}\n,v1={DIGEST}",
        f"t=1_767_225_600,v1={DIGEST}",
        "t=" + str(SENT_AT).translate({ord("0") + n: 0x0660 + n for n in range(10)}) + f",v1={DIGEST}",
        "t=abc,v1=" + DIGEST,
        "t=-1,v1=" + DIGEST,
        "t=" + "9" * 5000 + ",v1=" + DIGEST,
        # Signatures of the wrong shape.
        f"t={SENT_AT},v1={DIGEST.upper()}",
        f"t={SENT_AT},v1={DIGEST[:-1]}",
        f"t={SENT_AT},v1={DIGEST}0",
        f"t={SENT_AT},v1={DIGEST}\n",
        f"t={SENT_AT},v1={DIGEST[:-1]}\u00e9",
        f"t={SENT_AT},v1={DIGEST}\u00e9",
        # A known signature under a name that is not v1.
        f"t={SENT_AT},v2={DIGEST}",
    ],
)
def test_malformed_headers_are_rejected_without_an_exception(header):
    assert verify(header) is False


def test_several_signatures_can_be_sent_during_a_rotation():
    assert verify(f"t={SENT_AT},v1={OTHER},v1={DIGEST}")
    assert verify(f"t={SENT_AT},v1={DIGEST},v1={OTHER}")
    assert not verify(f"t={SENT_AT},v1={OTHER},v1={OTHER}")
    # A later scheme can be added without breaking receivers that only know v1.
    assert verify(f"t={SENT_AT},v1={DIGEST},v9=anything")


def test_every_signature_is_compared_in_constant_time(monkeypatch):
    compared = []

    def compare(expected, given):
        compared.append((expected, given))
        return hmac.compare_digest(expected, given)

    monkeypatch.setattr(signing, "hmac", type("Hmac", (), {"new": hmac.new, "compare_digest": compare}))
    assert verify(f"t={SENT_AT},v1={DIGEST},v1={OTHER}")
    assert compared == [(DIGEST, DIGEST), (DIGEST, OTHER)]


def test_an_empty_secret_is_refused_instead_of_checked():
    forged = f"t={SENT_AT},v1=" + hmac.new(b"", f"{SENT_AT}.".encode() + BODY, hashlib.sha256).hexdigest()
    with pytest.raises(ValueError, match="must not be empty"):
        verify(forged, secret="")


def test_readme_v2_example_runs():
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    section = readme.split("### Verify a V2 signature", 1)[1]
    exec(section.split("```python\n", 1)[1].split("```", 1)[0], {})


def deliver(factory, monkeypatch, secret, statuses, clock):
    """Deliver one event until the receiver is done with it, and return the requests."""
    monkeypatch.setattr(worker, "DELIVERY_URL", "https://receiver.example/webhook")
    monkeypatch.setattr(worker, "DELIVERY_SIGNING_SECRET", secret)
    monkeypatch.setattr(signing.time, "time", lambda: clock[0])
    with factory() as db:
        db.add(Event(event_type="test.event", payload={"name": "Zo\u00eb", "values": [1, 2]}))
        db.commit()
    requests, answers = [], iter(statuses)

    def handler(request):
        requests.append(request)
        return httpx.Response(next(answers))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        for _ in statuses:
            with factory() as db:
                due = db.scalar(select(Event.next_attempt_at))
            now = worker.aware_utc(due) + timedelta(seconds=1) if due else None
            worker.deliver_event(*worker.claim_events(now=now)[0], client=client)
            clock[0] += 3600
    return requests


def test_every_attempt_is_signed_afresh_over_the_bytes_on_the_wire(database, monkeypatch, caplog):
    with caplog.at_level(logging.DEBUG):
        requests = deliver(database, monkeypatch, SECRET, [503, 204], [SENT_AT + 0.9])

    assert [r.headers[TIMESTAMP_HEADER] for r in requests] == [str(SENT_AT), str(SENT_AT + 3600)]
    assert requests[0].content == requests[1].content
    for request in requests:
        sent_at = int(request.headers[TIMESTAMP_HEADER])
        header = request.headers[SIGNATURE_V2_HEADER]
        assert header.startswith(f"t={sent_at},v1=")
        assert verify_signature_v2(request.content, header, SECRET, now=sent_at)
        # V1 is still there, and has not changed.
        expected = hmac.new(SECRET.encode(), request.content, hashlib.sha256).hexdigest()
        assert request.headers[worker.SIGNATURE_HEADER] == "sha256=" + expected
        assert header.split("v1=")[1] not in caplog.text

    # A captured first attempt is refused by the time the retry is sent.
    captured = requests[0].headers[SIGNATURE_V2_HEADER]
    assert not verify_signature_v2(requests[0].content, captured, SECRET, now=SENT_AT + 3600)
    assert SECRET not in caplog.text
    with database() as db:
        stored = [db.scalar(select(Event)), *db.scalars(select(DeliveryAttempt))]
        assert SECRET not in str([vars(row) for row in stored])


def test_unsigned_deliveries_carry_no_signature_headers(database, monkeypatch):
    (request,) = deliver(database, monkeypatch, None, [204], [float(SENT_AT)])
    assert not [name for name in request.headers if name.startswith("x-relaygrid")]
