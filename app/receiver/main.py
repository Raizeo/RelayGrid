from typing import Any
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.db.models import Event

app = FastAPI(
    title="RelayGrid",
    description="Webhook delivery infrastructure",
    version="0.1.0",
)


class EventCreate(BaseModel):
    event_type: str = Field(min_length=1, max_length=255)
    payload: dict[str, Any]


class EventResponse(BaseModel):
    id: UUID
    event_type: str
    status: str


@app.get("/health")
def health_check(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "healthy", "database": "connected"}


@app.post("/v1/events", response_model=EventResponse, status_code=202)
def create_event(
    event_data: EventCreate,
    db: Session = Depends(get_db),
):
    event = Event(
        event_type=event_data.event_type,
        payload=event_data.payload,
    )

    try:
        db.add(event)
        db.commit()
        db.refresh(event)
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Failed to persist event",
        )

    return event
@app.post("/webhooks/test")
def test_webhook(payload: dict[str, Any]):
    print("Webhook delivered:", payload)

    return {
        "received": True,
        "message": "Webhook successfully delivered"
    }
