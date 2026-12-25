import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import mapped_column
from sqlalchemy.types import Uuid

from app.db.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Event(Base):
    __tablename__ = "events"

    id = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_type = mapped_column(String(255), nullable=False, index=True)
    payload = mapped_column(JSON().with_variant(JSONB, "postgresql"), nullable=False)
    status = mapped_column(String(30), nullable=False, default="pending", index=True)
    attempts = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at = mapped_column(DateTime(timezone=True), nullable=True)
    last_error = mapped_column(Text, nullable=True)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    delivered_at = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key = mapped_column(String(255), nullable=True, unique=True)
    request_id = mapped_column(String(64), nullable=True, index=True)
    processing_started_at = mapped_column(DateTime(timezone=True), nullable=True)


class DeliveryAttempt(Base):
    __tablename__ = "delivery_attempts"
    __table_args__ = (UniqueConstraint("event_id", "attempt_number"),)

    id = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id = mapped_column(Uuid(as_uuid=True), ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    attempt_number = mapped_column(Integer, nullable=False)
    status = mapped_column(String(30), nullable=False, default="processing")
    started_at = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    completed_at = mapped_column(DateTime(timezone=True), nullable=True)
    response_status = mapped_column(Integer, nullable=True)
    error = mapped_column(Text, nullable=True)
    duration_ms = mapped_column(Integer, nullable=True)
    next_retry_at = mapped_column(DateTime(timezone=True), nullable=True)
