"""Persisted explicit destination routing and payload-free delivery inspection."""

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.db.models import AuditLog, Destination, DestinationDelivery, DestinationAttempt, OrderingGroup
from app.delivery.network_policy import NetworkPolicy, NetworkPolicyError


class DestinationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=255)
    url: str = Field(min_length=1, max_length=2048)
    enabled: bool = True


class DestinationView(DestinationBody):
    model_config = ConfigDict(from_attributes=True)
    id: UUID


class DeliveryView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    event_id: UUID
    destination_id: UUID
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
        destination = db.get(Destination, UUID(destination_id))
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
        db.add(DestinationDelivery(
            event_id=event.id, destination_id=destination.id, target_url=destination.url,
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
        destination = Destination(**body.model_dump())
        db.add(destination)
        db.commit()
        return destination

    @router.get("/destinations", response_model=list[DestinationView])
    def listing(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), db: Session = Depends(get_db)):
        return db.scalars(select(Destination).order_by(Destination.created_at, Destination.id).limit(limit).offset(offset)).all()

    @router.put("/destinations/{destination_id}", response_model=DestinationView)
    def update(destination_id: UUID, body: DestinationBody, db: Session = Depends(get_db)):
        validate(body)
        destination = db.scalar(select(Destination).where(Destination.id == destination_id).with_for_update())
        if destination is None:
            raise HTTPException(404, "Destination not found")
        for key, value in body.model_dump().items():
            setattr(destination, key, value)
        db.commit()
        return destination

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
