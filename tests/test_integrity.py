import hashlib
import logging
from uuid import UUID

import pytest
from sqlalchemy import text

from app.db.models import Event
from app.integrity import payload_sha256, verify_payload


def test_key_order_does_not_change_the_digest():
    assert payload_sha256({"a": 1, "b": {"c": 2, "d": 3}}) == payload_sha256({"b": {"d": 3, "c": 2}, "a": 1})


def test_digest_is_over_compact_utf8_json():
    expected = hashlib.sha256('{"a":[1,2],"name":"नमस्ते"}'.encode("utf-8")).hexdigest()
    assert payload_sha256({"name": "नमस्ते", "a": [1, 2]}) == expected


def test_different_values_have_different_digests():
    assert payload_sha256({"a": True}) != payload_sha256({"a": 1})
    assert payload_sha256({"a": False}) != payload_sha256({"a": 0})
    assert payload_sha256({"a": "1"}) != payload_sha256({"a": 1})
    assert payload_sha256({"a": [1, 2]}) != payload_sha256({"a": [2, 1]})


def test_missing_digest_cannot_be_verified():
    assert verify_payload({"a": 1}, None) is None


NUMBERS = [1e16, 1e20, 1e23, -2.5e30, 1e300, -0.0, 100.0, 0.1, 1.5e-7, 2**70]


def post(client, payload, **headers):
    response = client.post("/v1/events", json={"event_type": "order.paid", "payload": payload}, headers=headers)
    assert response.status_code == 202, response.text
    return response.json()


def test_stored_numbers_still_match_their_digest(client):
    created = post(client, {"numbers": NUMBERS, "nested": [{"large": 1e22}]})

    fetched = client.get(f"/v1/events/{created['id']}").json()

    assert fetched["payload_sha256"] == created["payload_sha256"]
    assert created["integrity_verified"] is True
    assert fetched["integrity_verified"] is True
    assert client.post(f"/v1/events/{created['id']}/replay").status_code == 202


def test_replay_keeps_the_digest(client):
    created = post(client, {"b": 2, "a": 1})

    replayed = client.post(f"/v1/events/{created['id']}/replay").json()

    assert replayed["payload_sha256"] == created["payload_sha256"] == payload_sha256({"a": 1, "b": 2})
    assert replayed["integrity_verified"] is True


def test_event_without_a_digest_can_be_read_and_replayed(client, database):
    created = post(client, {"a": 1})
    with database() as db:
        db.get(Event, UUID(created["id"])).payload_sha256 = None
        db.commit()

    fetched = client.get(f"/v1/events/{created['id']}").json()
    replayed = client.post(f"/v1/events/{created['id']}/replay")

    assert (fetched["payload_sha256"], fetched["integrity_verified"]) == (None, None)
    assert replayed.status_code == 202
    assert replayed.json()["payload_sha256"] == payload_sha256({"a": 1})


def test_changed_payload_is_reported_and_not_replayed(client, database, caplog):
    created = post(client, {"card": "original-value"})
    with database() as db:
        db.get(Event, UUID(created["id"])).payload = {"card": "tampered-value"}
        db.commit()

    assert client.get(f"/v1/events/{created['id']}").json()["integrity_verified"] is False
    with caplog.at_level(logging.ERROR, logger="relaygrid.api"):
        response = client.post(f"/v1/events/{created['id']}/replay")

    assert response.status_code == 500
    assert response.json()["error"]["message"] == "payload_integrity_mismatch"
    record = next(r for r in caplog.records if r.message == "payload_integrity_mismatch")
    assert record.fields["event_id"] == created["id"]
    assert "value" not in caplog.text + str(record.fields)
    assert client.get("/v1/events").json()["total"] == 1


@pytest.mark.postgres
def test_migration_keeps_events_that_were_already_stored(postgres_url, tmp_path, monkeypatch):
    import shutil
    from pathlib import Path

    from sqlalchemy import create_engine

    from app.db import migrate as migrations

    source = Path(__file__).resolve().parents[1] / "migrations"
    for name in ("0001_durable_delivery.sql", "0002_trace_context.sql"):
        shutil.copy(source / name, tmp_path / name)
    monkeypatch.setattr(migrations, "DATABASE_URL", postgres_url)
    migrations.migrate(tmp_path)

    engine = create_engine(postgres_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO events (id, event_type, payload) "
                    "VALUES (gen_random_uuid(), 'old.event', '{\"a\": 1}')"
                )
            )
        assert migrations.migrate(source) == [
            "0003_delivery_error_codes.sql",
            "0004_security_audit_log.sql",
            "0005_payload_digest.sql",
            "0005_replay_idempotency.sql",
            "0005_timestamp_invariants.sql",
            "0007_event_schema_registry.sql",
            "0008_delivery_ordering.sql",
            "0009_destination_ordered_work.sql",
            "0010_destination_revisions.sql",
        ]
        with engine.connect() as connection:
            row = connection.execute(text("SELECT payload, payload_sha256 FROM events")).one()
        assert tuple(row) == ({"a": 1}, None)
    finally:
        engine.dispose()
