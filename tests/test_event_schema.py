import pytest
from pydantic import ValidationError

from app.receiver.main import EventCreate


def test_valid_event_creation():
    event = EventCreate(
        event_type="payment.succeeded",
        payload={
            "payment_id": "pay_123",
            "amount": 500,
        },
    )

    assert event.event_type == "payment.succeeded"
    assert event.payload["payment_id"] == "pay_123"


def test_event_type_cannot_be_empty():
    with pytest.raises(ValidationError):
        EventCreate(
            event_type="",
            payload={"payment_id": "pay_123"},
        )


def test_payload_is_required():
    with pytest.raises(ValidationError):
        EventCreate(event_type="payment.succeeded")
