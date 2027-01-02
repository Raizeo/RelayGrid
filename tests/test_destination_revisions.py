import json
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DatabaseError

from app.db.models import DestinationDelivery
from app.worker import main as worker
from tests.test_destination_ordering import MODELS


def create(client):
    response = client.post('/v1/destinations', json={
        'name': 'original', 'url': 'https://8.8.8.8/original',
        'headers': {'X-Region': 'west'}, 'max_attempts': 1,
        'signing_key_version': 'v1',
    })
    assert response.status_code == 201
    assert response.json()['expected_revision'] == 1
    assert response.json()['max_attempts'] == 1
    return response.json()['id']


def enqueue(client, identity):
    response = client.post('/v1/events', json={
        'event_type': 'revision.test', 'payload': {}, 'destination_ids': [identity],
    })
    assert response.status_code == 202
    return UUID(response.json()['id'])


def test_send_uses_original_configuration(client, database, monkeypatch, caplog):
    monkeypatch.setenv('DELIVERY_SIGNING_SECRETS_JSON', json.dumps({'v1': 'private-old-key', 'v2': 'private-new-key'}))
    identity = create(client)
    first = enqueue(client, identity)
    changed = client.put(f'/v1/destinations/{identity}', json={
        'name': 'new', 'url': 'https://8.8.8.8/new', 'expected_revision': 1,
        'signing_key_version': 'v2',
    })
    assert changed.status_code == 200
    second = enqueue(client, identity)
    requests = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: requests.append(request) or httpx.Response(503))) as transport:
        for claim in worker.claim_events(batch_size=10, **MODELS):
            worker.deliver_event(*claim, client=transport, **MODELS)
    old = next(request for request in requests if request.url.path == '/original')
    new = next(request for request in requests if request.url.path == '/new')
    assert old.headers['X-Region'] == 'west'
    assert old.headers[worker.SIGNATURE_HEADER] == worker.sign_body(old.content, 'private-old-key')
    assert new.headers[worker.SIGNATURE_HEADER] == worker.sign_body(new.content, 'private-new-key')
    with database() as db:
        a = db.scalar(select(DestinationDelivery).where(DestinationDelivery.event_id == first))
        b = db.scalar(select(DestinationDelivery).where(DestinationDelivery.event_id == second))
        assert a.destination_revision_id != b.destination_revision_id
        assert a.status == 'failed'
        assert b.status == 'retry_scheduled'
    history = client.get(f'/v1/destinations/{identity}/revisions').text
    assert 'private-old-key' not in history + caplog.text
    assert 'private-new-key' not in history + caplog.text


@pytest.mark.parametrize('control', ['disabled', 'revoked'])
def test_emergency_controls_block_queued_sends(client, database, monkeypatch, control):
    monkeypatch.setenv('DELIVERY_SIGNING_SECRETS_JSON', '{"v1":"private-key"}')
    identity = create(client)
    enqueue(client, identity)
    claim = worker.claim_events(**MODELS)[0]
    if control == 'disabled':
        assert client.put(f'/v1/destinations/{identity}', json={
            'name': 'disabled', 'url': 'https://8.8.8.8/original',
            'enabled': False, 'expected_revision': 1,
        }).status_code == 200
    else:
        monkeypatch.setenv('DELIVERY_SIGNING_SECRETS_JSON', '{}')
    requests = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: requests.append(request) or httpx.Response(204))) as transport:
        worker.deliver_event(*claim, client=transport, **MODELS)
    assert requests == []
    with database() as db:
        assert db.get(DestinationDelivery, claim[0]).status == 'failed'


def test_history_requires_authentication_and_credentials_are_redacted(client, monkeypatch, caplog):
    identity = create(client)
    rejected = client.post('/v1/destinations', json={
        'name': 'bad', 'url': 'https://8.8.8.8',
        'headers': {'Authorization': 'Bearer private-credential'},
    })
    assert rejected.status_code == 422
    assert 'private-credential' not in rejected.text + caplog.text
    monkeypatch.setenv('RELAYGRID_API_KEY', 'test-required-key')
    monkeypatch.setenv('RELAYGRID_AUTH_DISABLED', 'false')
    assert client.get(f'/v1/destinations/{identity}/revisions').status_code == 401
    assert client.post(f'/v1/destinations/{identity}/revisions/1/activate',
                       json={'expected_revision': 1}).status_code == 401


@pytest.mark.postgres
def test_revisions_reject_database_mutation(postgres):
    from app.db.models import Destination
    from app.receiver.destination_api import DestinationBody, add_revision

    with postgres() as db:
        destination = Destination(name='initial', url='https://8.8.8.8')
        db.add(destination)
        db.flush()
        revision = add_revision(db, destination, DestinationBody(name=destination.name, url=destination.url))
        revision_id = revision.id
        db.commit()
    for statement in ('UPDATE destination_revisions SET name = \'changed\' WHERE id = :id',
                      'DELETE FROM destination_revisions WHERE id = :id'):
        with pytest.raises(DatabaseError):
            with postgres() as db:
                db.execute(text(statement), {'id': revision_id})
                db.commit()
