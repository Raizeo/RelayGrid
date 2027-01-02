"""Persisted explicit destination routing and payload-free delivery inspection."""

from datetime import datetime, timezone
import re
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.db.models import AuditLog, Destination, DestinationDelivery, DestinationAttempt, DestinationRevision, OrderingGroup
from app.delivery.network_policy import NetworkPolicy, NetworkPolicyError


class DestinationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=255)
    url: str = Field(min_length=1, max_length=2048)
    enabled: bool = True
    headers: dict[str, str] = Field(default_factory=dict)
    max_attempts: int = Field(default=5, ge=1, le=100)
    retry_backoff_base_seconds: int = Field(default=2, ge=1, le=3600)
    retry_backoff_max_seconds: int = Field(default=300, ge=1, le=86400)
    signing_key_version: str | None = Field(default=None, min_length=1, max_length=128)
    expected_revision: int | None = Field(default=None, ge=1)

    @field_validator("headers")
    @classmethod
    def safe_headers(cls, value):
        if len(value) > 32 or any(
            not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}", key)
            or len(item) > 4096 or any(ord(char) < 32 or ord(char) > 126 for char in item)
            for key, item in value.items()
        ):
            raise ValueError("Invalid destination headers")
        forbidden = ("auth", "cookie", "token", "secret", "api-key", "credential", "signature")
        if any(any(marker in key.lower() for marker in forbidden) for key in value):
            raise ValueError("Credential headers cannot be stored in destination revisions")
        if any(key.lower() in {"host", "content-length", "transfer-encoding"} for key in value):
            raise ValueError("Transport-managed headers cannot be configured")
        return value



class DestinationView(DestinationBody):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    expected_revision: int | None = None


class RevisionBody(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    revision: int
    name: str
    url: str
    enabled: bool
    headers: dict[str, str]
    max_attempts: int
    retry_backoff_base_seconds: int = 2
    retry_backoff_max_seconds: int = 300
    signing_key_version: str | None
    created_at: datetime


class ActivationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)


def destination_view(destination, revision):
    values = RevisionBody.model_validate(revision).model_dump() if revision else {}
    values.pop("created_at", None)
    number = values.pop("revision", None)
    return dict(values, id=destination.id, name=destination.name, url=destination.url,
                enabled=destination.enabled, expected_revision=number)


def current_revision(db, destination):
    revision = db.get(DestinationRevision, destination.active_revision_id) if destination.active_revision_id else None
    if revision is None:
        revision = DestinationRevision(destination_id=destination.id, revision=1, name=destination.name,
            url=destination.url, enabled=destination.enabled, headers={}, max_attempts=5)
        db.add(revision)
        db.flush()
        destination.active_revision_id = revision.id
    return revision


def add_revision(db, destination, body):
    previous = db.get(DestinationRevision, destination.active_revision_id) if destination.active_revision_id else None
    current_number = previous.revision if previous else 0
    if body.expected_revision is not None and body.expected_revision != current_number:
        raise HTTPException(409, "Destination revision changed; reload before updating")
    next_number = (db.scalar(select(func.max(DestinationRevision.revision)).where(
        DestinationRevision.destination_id == destination.id)) or 0) + 1
    revision = DestinationRevision(destination_id=destination.id, revision=next_number,
        name=body.name, url=body.url, enabled=body.enabled, headers=body.headers,
        max_attempts=body.max_attempts, retry_backoff_base_seconds=body.retry_backoff_base_seconds,
        retry_backoff_max_seconds=body.retry_backoff_max_seconds, signing_key_version=body.signing_key_version)
    db.add(revision)
    db.flush()
    destination.name, destination.url, destination.enabled = body.name, body.url, body.enabled
    destination.active_revision_id = revision.id
    return revision


class DeliveryView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    event_id: UUID
    destination_id: UUID
    destination_revision_id: UUID | None
    status: str
    attempts: int
    ordering_key: str | None
    ordering_position: int | None
    ordering_released_at: datetime | None
    next_attempt_at: datetime | None
    lease_generation: int


def enqueue_destinations(db, event):
    """Allocate positions under per-group row locks, held until event commit.

    A stable destination order prevents deadlocks during overlapping fan-out.
    Counter rows outlive delivery retention; timestamps never define acceptance.
    """
    if event.destination_ids is None:
        return
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    for destination_id in sorted(event.destination_ids):
        destination = db.scalar(select(Destination).where(Destination.id == UUID(destination_id)).with_for_update())
        if destination is None or not destination.enabled:
            raise HTTPException(422, "Destination does not exist or is disabled")
        position = None
        if event.ordering_key is not None:
            position = db.scalar(
                insert(OrderingGroup).values(
                    destination_id=destination.id, ordering_key=event.ordering_key, last_position=1
                ).on_conflict_do_update(
                    index_elements=[OrderingGroup.destination_id, OrderingGroup.ordering_key],
                    set_={"last_position": OrderingGroup.last_position + 1},
                ).returning(OrderingGroup.last_position)
            )
        revision = current_revision(db, destination)
        if not revision.enabled:
            raise HTTPException(422, "Destination does not exist or is disabled")
        db.add(DestinationDelivery(
            event_id=event.id, destination_id=destination.id, destination_revision_id=revision.id,
            headers_snapshot=revision.headers, max_attempts_snapshot=revision.max_attempts,
            retry_backoff_base_snapshot=revision.retry_backoff_base_seconds,
            retry_backoff_max_snapshot=revision.retry_backoff_max_seconds,
            signing_key_version=revision.signing_key_version, target_url=revision.url,
            ordering_key=event.ordering_key, ordering_position=position,
        ))


def create_destination_router(auth):
    router = APIRouter(prefix="/v1", dependencies=[Depends(auth)], tags=["destinations"])

    def validate(body):
        try:
            NetworkPolicy().validate_url(body.url, resolve_dns=True)
        except (NetworkPolicyError, OSError):
            raise HTTPException(422, "Destination must resolve to a public HTTPS endpoint") from None

    @router.post("/destinations", response_model=DestinationView, status_code=201)
    def create(body: DestinationBody, db: Session = Depends(get_db)):
        validate(body)
        values = body.model_dump(exclude={"expected_revision"})
        destination = Destination(name=values["name"], url=values["url"], enabled=values["enabled"])
        db.add(destination)
        db.flush()
        add_revision(db, destination, body)
        db.commit()
        return destination_view(destination, db.get(DestinationRevision, destination.active_revision_id))

    @router.get("/destinations", response_model=list[DestinationView])
    def listing(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), db: Session = Depends(get_db)):
        rows = db.execute(select(Destination, DestinationRevision).outerjoin(
            DestinationRevision, Destination.active_revision_id == DestinationRevision.id
        ).order_by(Destination.created_at, Destination.id).limit(limit).offset(offset))
        return [destination_view(destination, revision) for destination, revision in rows]

    @router.put("/destinations/{destination_id}", response_model=DestinationView)
    def update(destination_id: UUID, body: DestinationBody, db: Session = Depends(get_db)):
        validate(body)
        destination = db.scalar(select(Destination).where(Destination.id == destination_id).with_for_update())
        if destination is None:
            raise HTTPException(404, "Destination not found")
        if body.expected_revision is None:
            raise HTTPException(428, "expected_revision is required for destination updates")
        add_revision(db, destination, body)
        db.commit()
        return destination_view(destination, db.get(DestinationRevision, destination.active_revision_id))

    @router.get("/destinations/{destination_id}/revisions", response_model=list[RevisionBody])
    def history(destination_id: UUID, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), db: Session = Depends(get_db)):
        if db.get(Destination, destination_id) is None:
            raise HTTPException(404, "Destination not found")
        return db.scalars(select(DestinationRevision).where(DestinationRevision.destination_id == destination_id).order_by(DestinationRevision.revision.desc()).limit(limit).offset(offset)).all()

    @router.post("/destinations/{destination_id}/revisions/{revision_number}/activate", response_model=DestinationView)
    def activate(destination_id: UUID, revision_number: int, body: ActivationBody, db: Session = Depends(get_db)):
        destination = db.scalar(select(Destination).where(Destination.id == destination_id).with_for_update())
        if destination is None:
            raise HTTPException(404, "Destination not found")
        revision = db.scalar(select(DestinationRevision).where(DestinationRevision.destination_id == destination_id, DestinationRevision.revision == revision_number))
        if revision is None:
            raise HTTPException(404, "Destination revision not found")
        add_revision(db, destination, DestinationBody(name=revision.name, url=revision.url, enabled=revision.enabled,
            headers=revision.headers, max_attempts=revision.max_attempts, signing_key_version=revision.signing_key_version,
            retry_backoff_base_seconds=revision.retry_backoff_base_seconds,
            retry_backoff_max_seconds=revision.retry_backoff_max_seconds,
            expected_revision=body.expected_revision))
        db.commit()
        return destination_view(destination, db.get(DestinationRevision, destination.active_revision_id))

    @router.get("/events/{event_id}/deliveries", response_model=list[DeliveryView])
    def deliveries(event_id: UUID, db: Session = Depends(get_db)):
        return db.scalars(select(DestinationDelivery).where(DestinationDelivery.event_id == event_id).order_by(DestinationDelivery.id)).all()

    @router.get("/deliveries/{delivery_id}", response_model=DeliveryView)
    def inspect_delivery(delivery_id: UUID, db: Session = Depends(get_db)):
        delivery = db.get(DestinationDelivery, delivery_id)
        if delivery is None:
            raise HTTPException(404, "Delivery not found")
        return delivery

    @router.get("/deliveries/{delivery_id}/attempts")
    def attempts(delivery_id: UUID, db: Session = Depends(get_db)):
        rows = db.scalars(select(DestinationAttempt).where(DestinationAttempt.delivery_id == delivery_id).order_by(DestinationAttempt.attempt_number)).all()
        return [dict(id=a.id, attempt_number=a.attempt_number, status=a.status,
                     lease_generation=a.lease_generation, response_status=a.response_status,
                     error_code=a.error_code, started_at=a.started_at, completed_at=a.completed_at) for a in rows]

    @router.post("/deliveries/{delivery_id}/ordering/release", response_model=DeliveryView)
    def release(delivery_id: UUID, request: Request, db: Session = Depends(get_db)):
        delivery = db.scalar(select(DestinationDelivery).where(DestinationDelivery.id == delivery_id).with_for_update())
        if delivery is None:
            raise HTTPException(404, "Delivery not found")
        if delivery.status != "failed" or delivery.ordering_key is None or delivery.ordering_released_at:
            raise HTTPException(409, "Only an unreleased failed ordered head can be released")
        earlier = db.scalar(select(DestinationDelivery.id).where(
            DestinationDelivery.destination_id == delivery.destination_id,
            DestinationDelivery.ordering_key == delivery.ordering_key,
            DestinationDelivery.ordering_position < delivery.ordering_position,
            DestinationDelivery.status != "delivered",
            DestinationDelivery.ordering_released_at.is_(None),
        ).limit(1))
        if earlier is not None:
            raise HTTPException(409, "Release the earlier blocking delivery first")
        delivery.ordering_released_at = datetime.now(timezone.utc)
        db.add(AuditLog(action="ordering.predecessor_released", resource_type="delivery",
                        resource_id=str(delivery.id), request_id=request.state.request_id,
                        audit_metadata={}))
        db.commit()
        return delivery

    return router
