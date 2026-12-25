import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

import httpx
from sqlalchemy import or_, select

from app.db.database import SessionLocal
from app.db.models import Event


DELIVERY_URL = "http://127.0.0.1:8001/webhooks/test"

BATCH_SIZE = 10
MAX_ATTEMPTS = 5
POLL_INTERVAL = 2


def claim_events():
    with SessionLocal() as db:
        with db.begin():
            now = datetime.now(timezone.utc)

            statement = (
                select(Event)
                .where(
                    Event.status == "pending",
                    or_(
                        Event.next_attempt_at.is_(None),
                        Event.next_attempt_at <= now,
                    ),
                )
                .order_by(Event.created_at)
                .limit(BATCH_SIZE)
                .with_for_update(skip_locked=True)
            )

            events = db.scalars(statement).all()

            event_ids = []

            for event in events:
                event.status = "processing"
                event.attempts += 1
                event_ids.append(event.id)

        return event_ids


def deliver_event(event_id: UUID):
    with SessionLocal() as db:
        event = db.get(Event, event_id)

        if event is None:
            return

        try:
            response = httpx.post(
                DELIVERY_URL,
                json={
                    "id": str(event.id),
                    "event_type": event.event_type,
                    "payload": event.payload,
                },
                timeout=10.0,
            )

            response.raise_for_status()

            event.status = "delivered"
            event.delivered_at = datetime.now(timezone.utc)
            event.last_error = None
            event.next_attempt_at = None

            print(f"Delivered event {event.id}")

        except httpx.HTTPError as exc:
            event.last_error = str(exc)

            if event.attempts >= MAX_ATTEMPTS:
                event.status = "failed"
                event.next_attempt_at = None
                print(f"Event permanently failed: {event.id}")
            else:
                delay = min(2 ** event.attempts, 300)

                event.status = "pending"
                event.next_attempt_at = (
                    datetime.now(timezone.utc)
                    + timedelta(seconds=delay)
                )

                print(
                    f"Delivery failed: {event.id}. "
                    f"Retrying in {delay}s"
                )

        db.commit()


def run_worker():
    print("RelayGrid worker started")

    while True:
        event_ids = claim_events()

        for event_id in event_ids:
            deliver_event(event_id)

        if not event_ids:
            time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    run_worker()
