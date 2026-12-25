import hmac
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.db.models import DeliveryAttempt, Event


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
            **getattr(record, "fields", {}),
        }
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(
            data, default=str
        )


handler = logging.StreamHandler()
handler.setFormatter(JsonFormatter())
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), handlers=[handler])
logger = logging.getLogger("relaygrid.api")
MAX_EVENT_PAYLOAD_BYTES = max(1024, int(os.getenv("MAX_EVENT_PAYLOAD_BYTES", str(1024 * 1024))))

app = FastAPI(
    title="RelayGrid",
    description="Durable webhook event ingestion and delivery",
    version="0.2.0",
)
cors_origins = [
    origin.strip()
    for origin in os.getenv("RELAYGRID_CORS_ORIGINS", "http://localhost:3000").split(",")
    if origin.strip()
]


class RequestIdMiddleware:
    def __init__(self, application):
        self.application = application

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.application(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        incoming = headers.get(b"x-request-id", b"").decode("latin-1")
        request_id = incoming if re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", incoming) else str(uuid4())
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_with_request_id(message):
            if message["type"] == "http.response.start":
                response_headers = message.setdefault("headers", [])
                if not any(name.lower() == b"x-request-id" for name, _ in response_headers):
                    response_headers.append((b"x-request-id", request_id.encode("ascii")))
            await send(message)

        await self.application(scope, receive, send_with_request_id)


app.add_middleware(RequestIdMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Idempotency-Key", "X-API-Key", "X-Request-ID"],
    expose_headers=["X-Request-ID"],
)


class EventCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    event_type: str = Field(min_length=1, max_length=255)
    payload: dict[str, Any]

    @field_validator("payload")
    @classmethod
    def enforce_payload_size(cls, payload: dict[str, Any]) -> dict[str, Any]:
        size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if size > MAX_EVENT_PAYLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Event payload exceeds configured size limit")
        return payload


class EventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    event_type: str
    payload: dict[str, Any]
    status: str
    attempts: int = 0
    created_at: datetime | None = None
    delivered_at: datetime | None = None
    next_attempt_at: datetime | None = None
    last_error: str | None = None
    request_id: str | None = None


class EventPage(BaseModel):
    items: list[EventResponse]
    total: int
    limit: int
    offset: int


class AttemptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    attempt_number: int
    status: str
    started_at: datetime
    completed_at: datetime | None
    response_status: int | None
    error: str | None
    duration_ms: int | None
    next_retry_at: datetime | None


async def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    expected = os.getenv("RELAYGRID_API_KEY")
    if expected and (x_api_key is None or not hmac.compare_digest(x_api_key, expected)):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


def request_id_for(request: Request) -> str:
    if request_id := getattr(request.state, "request_id", None):
        return request_id
    incoming = request.headers.get("x-request-id", "")
    return incoming if re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", incoming) else str(uuid4())


@app.get("/health")
def health_check(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Database unavailable") from None
    return {"status": "healthy", "database": "connected"}


@app.get("/ready")
def readiness_check(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT processing_started_at FROM events LIMIT 1"))
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Database schema unavailable") from None
    return {"status": "ready"}


@app.post("/v1/events", response_model=EventResponse, status_code=202)
def create_event(
    event_data: EventCreate,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
    _: None = Depends(require_api_key),
):
    def schema(value: Event) -> EventResponse:
        return EventResponse(
            id=value.id,
            event_type=value.event_type,
            payload=value.payload,
            status=value.status,
            attempts=value.attempts,
            created_at=value.created_at,
            delivered_at=value.delivered_at,
            next_attempt_at=value.next_attempt_at,
            last_error=value.last_error,
            request_id=value.request_id,
        )

    request_id = request_id_for(request)
    response.headers["X-Request-ID"] = request_id
    if idempotency_key is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,255}", idempotency_key):
        raise HTTPException(status_code=422, detail="Invalid Idempotency-Key")
    if idempotency_key:
        existing = db.scalar(select(Event).where(Event.idempotency_key == idempotency_key))
        if existing:
            response.status_code = 200
            return schema(existing)

    event = Event(
        event_type=event_data.event_type,
        payload=event_data.payload,
        idempotency_key=idempotency_key,
        request_id=request_id,
    )
    try:
        db.add(event)
        db.commit()
        db.refresh(event)
    except IntegrityError:
        db.rollback()
        if idempotency_key:
            existing = db.scalar(select(Event).where(Event.idempotency_key == idempotency_key))
            if existing:
                response.status_code = 200
                return schema(existing)
        logger.exception("event_persist_failed", extra={"fields": {"request_id": request_id}})
        raise HTTPException(status_code=500, detail="Failed to persist event") from None
    except SQLAlchemyError:
        db.rollback()
        logger.exception("event_persist_failed", extra={"fields": {"request_id": request_id}})
        raise HTTPException(status_code=500, detail="Failed to persist event") from None

    logger.info("event_accepted", extra={"fields": {"event_id": str(event.id), "request_id": request_id}})
    return schema(event)


@app.get("/v1/events", response_model=EventPage)
def list_events(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status: str | None = None,
    event_type: str | None = None,
    db: Session = Depends(get_db),
    _: None = Depends(require_api_key),
):
    if not 1 <= limit <= 200 or offset < 0:
        raise HTTPException(status_code=422, detail="Invalid pagination parameters")
    query = select(Event)
    count_query = select(func.count()).select_from(Event)
    if status:
        query = query.where(Event.status == status)
        count_query = count_query.where(Event.status == status)
    if event_type:
        query = query.where(Event.event_type == event_type)
        count_query = count_query.where(Event.event_type == event_type)
    items = db.scalars(query.order_by(Event.created_at.desc(), Event.id).limit(limit).offset(offset)).all()
    return EventPage(
        items=[
            EventResponse(
                id=event.id,
                event_type=event.event_type,
                payload=event.payload,
                status=event.status,
                attempts=event.attempts,
                created_at=event.created_at,
                delivered_at=event.delivered_at,
                next_attempt_at=event.next_attempt_at,
                last_error=event.last_error,
                request_id=event.request_id,
            )
            for event in items
        ],
        total=db.scalar(count_query) or 0,
        limit=limit,
        offset=offset,
    )


@app.get("/v1/events/{event_id}", response_model=EventResponse)
def get_event(event_id: UUID, db: Session = Depends(get_db), _: None = Depends(require_api_key)):
    event = db.get(Event, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")
    return EventResponse(
        id=event.id,
        event_type=event.event_type,
        payload=event.payload,
        status=event.status,
        attempts=event.attempts,
        created_at=event.created_at,
        delivered_at=event.delivered_at,
        next_attempt_at=event.next_attempt_at,
        last_error=event.last_error,
        request_id=event.request_id,
    )


@app.get("/v1/events/{event_id}/attempts", response_model=list[AttemptResponse])
def list_attempts(event_id: UUID, db: Session = Depends(get_db), _: None = Depends(require_api_key)):
    if db.get(Event, event_id) is None:
        raise HTTPException(status_code=404, detail="Event not found")
    attempts = db.scalars(
        select(DeliveryAttempt).where(DeliveryAttempt.event_id == event_id).order_by(DeliveryAttempt.attempt_number)
    ).all()
    return [
        AttemptResponse(
            id=attempt.id,
            attempt_number=attempt.attempt_number,
            status=attempt.status,
            started_at=attempt.started_at,
            completed_at=attempt.completed_at,
            response_status=attempt.response_status,
            error=attempt.error,
            duration_ms=attempt.duration_ms,
            next_retry_at=attempt.next_retry_at,
        )
        for attempt in attempts
    ]


@app.post("/v1/events/{event_id}/replay", response_model=EventResponse, status_code=202)
def replay_event(
    event_id: UUID,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    _: None = Depends(require_api_key),
):
    original = db.get(Event, event_id)
    if original is None:
        raise HTTPException(status_code=404, detail="Event not found")
    request_id = request_id_for(request)
    response.headers["X-Request-ID"] = request_id
    replay = Event(event_type=original.event_type, payload=original.payload, request_id=request_id)
    db.add(replay)
    db.commit()
    db.refresh(replay)
    return EventResponse(
        id=replay.id,
        event_type=replay.event_type,
        payload=replay.payload,
        status=replay.status,
        attempts=replay.attempts,
        created_at=replay.created_at,
        delivered_at=replay.delivered_at,
        next_attempt_at=replay.next_attempt_at,
        last_error=replay.last_error,
        request_id=replay.request_id,
    )


@app.post("/webhooks/test")
def test_webhook(payload: dict[str, Any]):
    return {"received": True, "message": "Webhook successfully delivered"}
