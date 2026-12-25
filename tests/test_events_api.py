from uuid import UUID

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request

from app.receiver import main as receiver
from app.db.models import Event


def request(request_id=None):
    headers = [] if request_id is None else [(b"x-request-id", request_id.encode())]
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/events",
            "raw_path": b"/v1/events",
            "query_string": b"",
            "headers": headers,
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1234),
        }
    )


def test_event_ingestion_lists_details_and_attempt_history(database):
    with database() as db:
        response = Response()
        event = receiver.create_event(
            receiver.EventCreate(event_type=" payment.succeeded ", payload={"id": "pay_1"}),
            request("request-123"),
            response,
            idempotency_key=None,
            db=db,
            _=None,
        )
        route = next(route for route in receiver.app.routes if route.path == "/v1/events" and "POST" in route.methods)
        assert route.status_code == 202
        assert event.event_type == "payment.succeeded"
        assert event.status == "pending"
        assert UUID(str(event.id))
        assert response.headers["x-request-id"] == "request-123"

        page = receiver.list_events(limit=10, offset=0, status="pending", event_type=None, db=db, _=None)
        assert page.total == 1
        assert page.items[0].id == event.id
        detail = receiver.get_event(event.id, db=db, _=None)
        assert detail.payload == {"id": "pay_1"}
        assert receiver.list_attempts(event.id, db=db, _=None) == []


def test_idempotency_key_returns_existing_event(database):
    body = receiver.EventCreate(event_type="order.created", payload={"id": "ord_1"})
    with database() as db:
        first_response = Response()
        first = receiver.create_event(body, request(), first_response, "order-1", db, None)
        repeated_response = Response()
        repeated = receiver.create_event(body, request(), repeated_response, "order-1", db, None)
        route = next(route for route in receiver.app.routes if route.path == "/v1/events" and "POST" in route.methods)
        assert route.status_code == 202
        assert repeated_response.status_code == 200
        assert repeated.id == first.id
        assert receiver.list_events(limit=50, offset=0, status=None, event_type=None, db=db, _=None).total == 1


def test_database_unique_key_rolls_back_duplicate_transaction(database):
    with database() as db:
        db.add_all(
            [
                Event(event_type="test", payload={}, idempotency_key="same-key"),
                Event(event_type="test", payload={}, idempotency_key="same-key"),
            ]
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        assert db.scalar(select(func.count()).select_from(Event)) == 0


def test_validation_and_pagination_limits(database):
    with pytest.raises(Exception):
        receiver.EventCreate(event_type="", payload={})
    with pytest.raises(Exception):
        receiver.EventCreate(event_type="ok", payload={}, other=1)
    with database() as db, pytest.raises(HTTPException):
        receiver.list_events(limit=0, offset=0, status=None, event_type=None, db=db, _=None)


def test_payload_size_limit_returns_413(monkeypatch):
    monkeypatch.setattr(receiver, "MAX_EVENT_PAYLOAD_BYTES", 8)
    with pytest.raises(HTTPException) as error:
        receiver.EventCreate(event_type="large.payload", payload={"value": "too large"})
    assert error.value.status_code == 413


def test_replay_creates_a_new_event(database):
    with database() as db:
        original = receiver.create_event(
            receiver.EventCreate(event_type="user.created", payload={"id": 4}),
            request(),
            Response(),
            idempotency_key=None,
            db=db,
            _=None,
        )
        replay = receiver.replay_event(original.id, request(), Response(), db, None)
        assert replay.id != original.id
        assert replay.event_type == original.event_type
        page = receiver.list_events(limit=50, offset=0, status=None, event_type=None, db=db, _=None)
        assert page.total == 2


def test_configured_api_key_is_required(monkeypatch):
    monkeypatch.setenv("RELAYGRID_API_KEY", "test-key")
    with pytest.raises(HTTPException) as missing:
        import asyncio

        asyncio.run(receiver.require_api_key(None))
    assert missing.value.status_code == 401
    asyncio.run(receiver.require_api_key("test-key"))
