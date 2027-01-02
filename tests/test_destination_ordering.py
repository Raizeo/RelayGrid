from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import UUID

import httpx
import pytest
from fastapi import Response
from fastapi import HTTPException
from sqlalchemy import select
from starlette.requests import Request

from app.db.models import Destination, DestinationDelivery, DestinationAttempt, DestinationRevision
from app.receiver import main as receiver
from app.receiver.destination_api import DestinationBody, add_revision
from app.worker import main as worker

MODELS = dict(work_model=DestinationDelivery, attempt_model=DestinationAttempt)


def destinations(factory):
    with factory() as db:
        rows = [Destination(name=str(n), url=f"https://8.8.8.8/{n}") for n in range(2)]
        db.add_all(rows)
        db.commit()
        return [str(row.id) for row in rows]


def accept(factory, ids, key="account-1"):
    with factory() as db:
        return receiver.create_event(
            receiver.EventCreate(event_type="account.updated", payload={"secret": "private"},
                                 destination_ids=ids, ordering_key=key),
            Request({"type": "http", "method": "POST", "path": "/v1/events", "headers": []}),
            Response(), idempotency_key=None, db=db, _=None,
        ).id


def send(claim, status):
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(status))) as client:
        worker.deliver_event(*claim, client=client, **MODELS)


def test_fanout_failure_blocks_only_its_destination(database, client):
    ids = destinations(database)
    first, second = accept(database, ids), accept(database, ids)
    assert worker.claim_events() == []  # No accidental legacy delivery.
    claims = worker.claim_events(batch_size=10, **MODELS)
    assert len(claims) == 2
    with database() as db:
        claims.sort(key=lambda claim: str(db.get(DestinationDelivery, claim[0]).destination_id))
    send(claims[0], 400)
    send(claims[1], 204)
    next_claims = worker.claim_events(batch_size=10, **MODELS)
    assert len(next_claims) == 1
    with database() as db:
        assert db.get(DestinationDelivery, next_claims[0][0]).event_id == second
    view = client.get(f"/v1/events/{first}/deliveries")
    assert view.status_code == 200
    assert "private" not in view.text and "payload" not in view.text
    failed_id = claims[0][0]
    released = client.post(f"/v1/deliveries/{failed_id}/ordering/release")
    assert released.status_code == 200
    assert len(worker.claim_events(**MODELS)) == 1
    assert client.post(f"/v1/deliveries/{failed_id}/ordering/release").status_code == 409


def test_retry_processing_and_fencing(database):
    ids = destinations(database)[:1]
    accept(database, ids)
    accept(database, ids)
    first = worker.claim_events(**MODELS)[0]
    assert worker.claim_events(**MODELS) == []
    send(first, 503)
    assert worker.claim_events(**MODELS) == []
    with database() as db:
        work = db.get(DestinationDelivery, first[0])
        work.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    second = worker.claim_events(**MODELS)[0]
    with database() as db:
        assert db.get(DestinationDelivery, first[0]).lease_generation == 2
        # Even a stale attempt left in processing cannot pass its generation check.
        db.get(DestinationAttempt, first[1]).status = "processing"
        db.commit()
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(204))) as client:
        worker.deliver_event(*first, client=client, **MODELS)
        assert worker.send_and_record({}, *first, client, **MODELS) is None
    assert calls == []
    send(second, 204)
    assert len(worker.claim_events(**MODELS)) == 1


def test_destination_registration_validation_and_disable(client):
    for url in ("http://8.8.8.8", "https://127.0.0.1", "https://169.254.169.254"):
        assert client.post("/v1/destinations", json={"name": "test", "url": url}).status_code == 422
    created = client.post("/v1/destinations", json={"name": "public", "url": "https://8.8.8.8"})
    assert created.status_code == 201
    identity = created.json()["id"]
    assert client.put(f"/v1/destinations/{identity}", json={"name": "public", "url": "https://8.8.8.8", "enabled": False, "expected_revision": 1}).status_code == 200
    assert client.post("/v1/events", json={"event_type": "test", "payload": {}, "destination_ids": [identity]}).status_code == 422


def test_destination_revision_snapshots_and_rollback(client, database):
    created = client.post("/v1/destinations", json={"name": "v1", "url": "https://8.8.8.8/v1"})
    destination_id = created.json()["id"]
    assert created.status_code == 201
    assert client.post("/v1/events", json={"event_type": "test", "payload": {}, "destination_ids": [destination_id]}).status_code == 202
    updated = client.put(f"/v1/destinations/{destination_id}", json={
        "name": "v2", "url": "https://8.8.8.8/v2", "headers": {"X-Region": "west"},
        "max_attempts": 3, "signing_key_version": "key-v2", "expected_revision": 1,
    })
    assert updated.status_code == 200
    assert client.put(f"/v1/destinations/{destination_id}", json={
        "name": "stale", "url": "https://8.8.8.8/stale", "expected_revision": 1,
    }).status_code == 409
    with database() as db:
        queued = db.scalar(select(DestinationDelivery).order_by(DestinationDelivery.created_at))
        assert queued.target_url == "https://8.8.8.8/v1"
        assert queued.destination_revision_id is not None
        assert queued.max_attempts_snapshot == 5
    history = client.get(f"/v1/destinations/{destination_id}/revisions")
    assert history.status_code == 200
    assert [row["revision"] for row in history.json()] == [2, 1]
    assert "secret" not in history.text.lower()
    activated = client.post(f"/v1/destinations/{destination_id}/revisions/1/activate", json={"expected_revision": 2})
    assert activated.status_code == 200
    with database() as db:
        rows = db.scalars(select(DestinationRevision).where(DestinationRevision.destination_id == UUID(destination_id))).all()
        assert len(rows) == 3
        assert rows[-1].url == "https://8.8.8.8/v1"


@pytest.mark.postgres
def test_concurrent_destination_updates_reject_stale_revision(postgres):
    destination_id = UUID(destinations(postgres)[0])
    accept(postgres, [str(destination_id)])
    start = Barrier(2)

    def update(url):
        start.wait(10)
        try:
            with postgres() as db:
                destination = db.scalar(select(Destination).where(Destination.id == destination_id).with_for_update())
                add_revision(db, destination, DestinationBody(name="updated", url=url, expected_revision=1))
                db.commit()
                return 200
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(2) as pool:
        statuses = list(pool.map(update, ("https://8.8.8.8/a", "https://8.8.8.8/b")))
    assert sorted(statuses) == [200, 409]
    with postgres() as db:
        assert db.scalar(select(DestinationRevision.revision).where(
            DestinationRevision.destination_id == destination_id,
            DestinationRevision.revision == 2,
        )) == 2


@pytest.mark.postgres
def test_concurrent_destination_acceptance_and_claims(postgres):
    ids = destinations(postgres)
    start = Barrier(4)

    def ingest(n):
        start.wait(10)
        return accept(postgres, ids if n % 2 else list(reversed(ids)))

    with ThreadPoolExecutor(4) as pool:
        events = list(pool.map(ingest, range(4)))
    with postgres() as db:
        for destination_id in ids:
            works = db.scalars(select(DestinationDelivery).where(DestinationDelivery.destination_id == UUID(destination_id)).order_by(DestinationDelivery.ordering_position)).all()
            assert [w.ordering_position for w in works] == [1, 2, 3, 4]
            # Force equal timestamps; positions, not UUIDs or timestamps, control order.
            for work in works:
                work.created_at = datetime(2027, 1, 1, tzinfo=timezone.utc)
        db.commit()
    start = Barrier(4)

    def claim(_):
        start.wait(10)
        return worker.claim_events(batch_size=8, **MODELS)

    with ThreadPoolExecutor(4) as pool:
        claims = [item for batch in pool.map(claim, range(4)) for item in batch]
    assert len(claims) == 2
    with postgres() as db:
        assert {db.get(DestinationDelivery, c[0]).ordering_position for c in claims} == {1}
        assert len({db.get(DestinationDelivery, c[0]).destination_id for c in claims}) == 2
    assert len(set(events)) == 4
