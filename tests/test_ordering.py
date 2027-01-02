"""Tests for ordered delivery per (destination_key, ordering_key) (issue #161)."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.db.models import Event
from app.delivery.ordering import (
    DEFAULT_DESTINATION_KEY,
    ORDERING_FAILURE_POLICY,
    destination_key_for_url,
    ordering_group_lock_key,
    validate_ordering_key,
)
from app.worker import main as worker


def _mock_client(status_code: int) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(status_code))
    )


@pytest.mark.parametrize(
    "valid",
    [
        None,
        "acct-1",
        "tenant_42:user.99/stream",
        "A" * 128,
        "0",
    ],
)
def test_validate_ordering_key_accepts_valid_values(valid: str | None) -> None:
    assert validate_ordering_key(valid) == valid


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "   ",
        " acct-1",
        "acct-1 ",
        "-starts-with-dash",
        "has space",
        "bad\x00nul",
        "bad\nnewline",
        "acct;drop",
        "a" * 129,
    ],
)
def test_validate_ordering_key_rejects_invalid_values(invalid: str) -> None:
    with pytest.raises(ValueError, match="ordering_key"):
        validate_ordering_key(invalid)


def test_destination_key_strips_userinfo_path_query_and_fragment() -> None:
    assert (
        destination_key_for_url("https://user:secret@Hooks.Example.COM:8443/path?tok=1#frag")
        == "https://hooks.example.com:8443"
    )
    assert destination_key_for_url(None) == DEFAULT_DESTINATION_KEY
    assert destination_key_for_url("ftp://example.com") == DEFAULT_DESTINATION_KEY
    assert ordering_group_lock_key("https://a.test", "k1") != ordering_group_lock_key(
        "https://b.test", "k1"
    )


def test_equal_timestamps_deliver_in_acceptance_order_and_block_successors(
    sqlite, monkeypatch
) -> None:
    session_factory = sqlite
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 2)

    same_ts = datetime.now(timezone.utc) - timedelta(minutes=5)
    # Give the second accepted event a lexicographically smaller UUID to prove
    # ordering_seq (not random UUID) enforces strict acceptance order.
    id_first = uuid4()
    id_second = uuid4()
    if id_second > id_first:
        id_first, id_second = id_second, id_first

    with session_factory() as db, db.begin():
        e1 = Event(
            id=id_first,
            event_type="acct.updated",
            payload={"step": 1},
            status="pending",
            created_at=same_ts,
            destination_key="https://hooks.example.com",
            ordering_key="acct-1",
            ordering_seq=1,
        )
        e2 = Event(
            id=id_second,
            event_type="acct.deleted",
            payload={"step": 2},
            status="pending",
            created_at=same_ts,
            destination_key="https://hooks.example.com",
            ordering_key="acct-1",
            ordering_seq=2,
        )
        db.add_all([e1, e2])

    # Only e1 may be claimed even with batch_size=10.
    first_claim = worker.claim_events(now=same_ts, batch_size=10)
    assert [eid for eid, _ in first_claim] == [id_first]

    # While e1 is processing, e2 remains blocked.
    assert worker.claim_events(now=same_ts, batch_size=10) == []

    # Force a retryable failure on e1 -> e2 MUST stay blocked during retry_scheduled!
    with _mock_client(503) as retry_client:
        worker.deliver_event(id_first, first_claim[0][1], retry_client)

    with session_factory() as db:
        assert db.get(Event, id_first).status == "retry_scheduled"
    assert worker.claim_events(now=same_ts, batch_size=10) == []

    # Advance past retry backoff, complete e1 successfully -> e2 is now unblocked.
    later = same_ts + timedelta(hours=1)
    retry_claim = worker.claim_events(now=later, batch_size=10)
    assert [eid for eid, _ in retry_claim] == [id_first]
    with _mock_client(200) as ok_client:
        worker.deliver_event(id_first, retry_claim[0][1], ok_client)

    second_claim = worker.claim_events(now=later, batch_size=10)
    assert [eid for eid, _ in second_claim] == [id_second]


def test_different_keys_and_unordered_events_claim_concurrently(sqlite, monkeypatch) -> None:
    session_factory = sqlite
    monkeypatch.setattr(worker, "SessionLocal", session_factory)

    now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    with session_factory() as db, db.begin():
        events = [
            Event(
                event_type="ord.k1",
                payload={},
                status="pending",
                created_at=now,
                destination_key="dest-a",
                ordering_key="k1",
                ordering_seq=1,
            ),
            Event(
                event_type="ord.k1.next",
                payload={},
                status="pending",
                created_at=now,
                destination_key="dest-a",
                ordering_key="k1",
                ordering_seq=2,
            ),
            Event(
                event_type="ord.k2",
                payload={},
                status="pending",
                created_at=now,
                destination_key="dest-a",
                ordering_key="k2",
                ordering_seq=1,
            ),
            Event(
                event_type="ord.dest_b.k1",
                payload={},
                status="pending",
                created_at=now,
                destination_key="dest-b",
                ordering_key="k1",
                ordering_seq=1,
            ),
            Event(
                event_type="unordered.1",
                payload={},
                status="pending",
                created_at=now,
                destination_key="dest-a",
                ordering_key=None,
            ),
            Event(
                event_type="unordered.2",
                payload={},
                status="pending",
                created_at=now,
                destination_key="dest-a",
                ordering_key=None,
            ),
        ]
        db.add_all(events)
        db.flush()
        blocked_id = events[1].id
        expected = {events[0].id, events[2].id, events[3].id, events[4].id, events[5].id}

    claimed = worker.claim_events(now=now, batch_size=10)
    claimed_ids = {eid for eid, _ in claimed}
    assert claimed_ids == expected
    assert blocked_id not in claimed_ids


def test_failed_predecessor_blocks_until_explicit_operator_release(
    sqlite, monkeypatch
) -> None:
    from fastapi.testclient import TestClient

    from app.receiver import main as receiver

    session_factory = sqlite
    monkeypatch.setattr(worker, "SessionLocal", session_factory)
    monkeypatch.setenv("RELAYGRID_AUTH_DISABLED", "true")
    monkeypatch.delenv("RELAYGRID_API_KEY", raising=False)

    def override_get_db():
        with session_factory() as db:
            yield db

    receiver.app.dependency_overrides[receiver.get_db] = override_get_db
    try:
        with TestClient(receiver.app) as test_client:
            r1 = test_client.post(
                "/v1/events",
                json={
                    "event_type": "order.created",
                    "payload": {"secret": "do-not-leak"},
                    "ordering_key": "order-99",
                },
            )
            r2 = test_client.post(
                "/v1/events",
                json={
                    "event_type": "order.shipped",
                    "payload": {"secret": "also-hidden"},
                    "ordering_key": "order-99",
                },
            )
            assert r1.status_code == 202, r1.text
            assert r2.status_code == 202, r2.text
            e1_id = r1.json()["id"]
            e2_id = r2.json()["id"]
            assert r1.json()["ordering_key"] == "order-99"
            assert r1.json()["ordering_seq"] == 1
            assert r2.json()["ordering_seq"] == 2

            # Idempotency-Key reused with a different ordering_key returns 409.
            idem1 = test_client.post(
                "/v1/events",
                headers={"Idempotency-Key": "idem-ord-1"},
                json={"event_type": "a", "payload": {"x": 1}, "ordering_key": "k-a"},
            )
            idem2 = test_client.post(
                "/v1/events",
                headers={"Idempotency-Key": "idem-ord-1"},
                json={"event_type": "a", "payload": {"x": 1}, "ordering_key": "k-b"},
            )
            assert idem1.status_code == 202
            assert idem2.status_code == 409

            # Invalid ordering_key rejected with 422.
            bad = test_client.post(
                "/v1/events",
                json={"event_type": "a", "payload": {}, "ordering_key": "bad key!"},
            )
            assert bad.status_code == 422

            # Claim and permanently fail e1 (HTTP 400).
            now = datetime.now(timezone.utc)
            claim1 = worker.claim_events(now=now, batch_size=10)
            target = next(pair for pair in claim1 if str(pair[0]) == e1_id)
            with _mock_client(400) as bad_client:
                worker.deliver_event(target[0], target[1], bad_client)

            # e2 MUST remain blocked — never silently skipped!
            claim2 = worker.claim_events(now=now, batch_size=10)
            assert all(str(eid) != e2_id for eid, _ in claim2)

            # Inspection API reports head-of-line failure WITHOUT leaking payload contents.
            inspected = test_client.get(
                "/v1/events/ordering-groups", params={"blocked_only": "true"}
            )
            assert inspected.status_code == 200, inspected.text
            raw_text = inspected.text
            assert "do-not-leak" not in raw_text
            assert "also-hidden" not in raw_text
            groups = inspected.json()
            assert len(groups) == 1
            assert groups[0]["ordering_key"] == "order-99"
            assert groups[0]["policy"] == ORDERING_FAILURE_POLICY
            assert groups[0]["head_event_id"] == e1_id
            assert groups[0]["head_status"] == "failed"
            assert groups[0]["blocked_by_failure"] is True

            # Cannot release a non-failed event (409).
            assert (
                test_client.post(f"/v1/events/{e2_id}/release-ordering-block").status_code
                == 409
            )

            # Explicit operator release unblocks e2 idempotently.
            rel = test_client.post(f"/v1/events/{e1_id}/release-ordering-block")
            assert rel.status_code == 200, rel.text
            assert rel.json()["ordering_released_at"] is not None
            rel2 = test_client.post(f"/v1/events/{e1_id}/release-ordering-block")
            assert rel2.status_code == 200
            assert (
                rel2.json()["ordering_released_at"] == rel.json()["ordering_released_at"]
            )

            claim3 = worker.claim_events(now=now, batch_size=10)
            assert any(str(eid) == e2_id for eid, _ in claim3)
    finally:
        receiver.app.dependency_overrides.pop(receiver.get_db, None)


def test_ordered_vs_unordered_claim_benchmark(sqlite, monkeypatch) -> None:
    """Measure claim overhead comparing unordered vs distinct-key ordered batches."""
    session_factory = sqlite
    monkeypatch.setattr(worker, "SessionLocal", session_factory)

    now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    count = 50
    with session_factory() as db, db.begin():
        for i in range(count):
            db.add(Event(event_type="bench.u", payload={"i": i}, status="pending", created_at=now))
    t0 = time.perf_counter()
    u_claimed = worker.claim_events(now=now, batch_size=count)
    unordered_ms = (time.perf_counter() - t0) * 1000.0
    assert len(u_claimed) == count

    with session_factory() as db, db.begin():
        for i in range(count):
            db.add(
                Event(
                    event_type="bench.o",
                    payload={"i": i},
                    status="pending",
                    created_at=now,
                    destination_key="https://bench.example",
                    ordering_key=f"key-{i}",
                    ordering_seq=i + 1,
                )
            )
    t1 = time.perf_counter()
    o_claimed = worker.claim_events(now=now, batch_size=count)
    ordered_ms = (time.perf_counter() - t1) * 1000.0
    assert len(o_claimed) == count

    with session_factory() as db:
        assert db.scalars(select(Event).where(Event.status == "processing")).all()
    assert unordered_ms >= 0.0 and ordered_ms >= 0.0
