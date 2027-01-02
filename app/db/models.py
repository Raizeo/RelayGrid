import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    CheckConstraint,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import mapped_column, relationship, synonym
from sqlalchemy.types import Uuid

from app.db.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        CheckConstraint(
            "(status IN ('pending', 'routed') AND processing_started_at IS NULL AND next_attempt_at IS NULL AND delivered_at IS NULL) "
            "OR (status = 'processing' AND processing_started_at IS NOT NULL AND next_attempt_at IS NULL AND delivered_at IS NULL) "
            "OR (status = 'retry_scheduled' AND processing_started_at IS NULL AND next_attempt_at IS NOT NULL AND delivered_at IS NULL) "
            "OR (status = 'delivered' AND processing_started_at IS NULL AND next_attempt_at IS NULL AND delivered_at IS NOT NULL) "
            "OR (status = 'failed' AND processing_started_at IS NULL AND next_attempt_at IS NULL AND delivered_at IS NULL)",
            name="ck_events_timestamp_invariants",
        ),
        CheckConstraint("(schema_id IS NULL) = (schema_version IS NULL)", name="ck_events_schema_pair"),
        ForeignKeyConstraint(
            ["schema_id", "schema_version"],
            ["event_schema_versions.schema_id", "event_schema_versions.version"],
            name="fk_events_schema_version",
        ),
        Index("ix_events_ordering_key_created_id", "ordering_key", "created_at", "id"),
    )

    id = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_type = mapped_column(String(255), nullable=False, index=True)
    payload = mapped_column(JSON().with_variant(JSONB, "postgresql"), nullable=False)
    status = mapped_column(String(30), nullable=False, default="pending", index=True)
    attempts = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at = mapped_column(DateTime(timezone=True), nullable=True)
    last_error = mapped_column(Text, nullable=True)
    error_code = mapped_column(String(32), nullable=True)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    delivered_at = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key = mapped_column(String(255), nullable=True, unique=True)
    request_id = mapped_column(String(64), nullable=True, index=True)
    processing_started_at = mapped_column(DateTime(timezone=True), nullable=True)
    traceparent = mapped_column(String(55), nullable=True)
    # Only set on replays that were requested with an Idempotency-Key.
    replay_idempotency_key = mapped_column(String(255), nullable=True, unique=True)
    replay_source_id = mapped_column(Uuid(as_uuid=True), nullable=True)

    payload_sha256 = mapped_column(String(64), nullable=True)
    schema_id = mapped_column(String(255), nullable=True)
    schema_version = mapped_column(Integer, nullable=True)
    ordering_key = mapped_column(String(255), nullable=True)
    ordering_released_at = mapped_column(DateTime(timezone=True), nullable=True)
    destination_ids = mapped_column(JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"), nullable=True)
    lease_generation = mapped_column(Integer, nullable=False, default=0, server_default="0")


class EventSchemaVersion(Base):
    """Immutable. PostgreSQL rules ignore updates and deletes."""

    __tablename__ = "event_schema_versions"

    schema_id = mapped_column(String(255), primary_key=True)
    version = mapped_column(Integer, primary_key=True, autoincrement=False)
    document = mapped_column(JSON().with_variant(JSONB, "postgresql"), nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class EventSchemaActivation(Base):
    """A version that has been activated. The highest sequence is the active one."""

    __tablename__ = "event_schema_activations"
    __table_args__ = (
        UniqueConstraint("schema_id", "sequence"),
        ForeignKeyConstraint(
            ["schema_id", "version"],
            ["event_schema_versions.schema_id", "event_schema_versions.version"],
        ),
    )

    schema_id = mapped_column(String(255), primary_key=True)
    version = mapped_column(Integer, primary_key=True, autoincrement=False)
    sequence = mapped_column(Integer, nullable=False)
    activated_at = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class DeliveryAttempt(Base):
    __tablename__ = "delivery_attempts"
    __table_args__ = (
        UniqueConstraint("event_id", "attempt_number"),
        CheckConstraint(
            "(status = 'processing' AND completed_at IS NULL AND next_retry_at IS NULL) "
            "OR (status = 'retry_scheduled' AND completed_at IS NOT NULL AND completed_at >= started_at "
            "AND next_retry_at IS NOT NULL AND next_retry_at >= completed_at) "
            "OR ((status = 'delivered' OR status = 'failed' OR status = 'interrupted') AND completed_at IS NOT NULL "
            "AND completed_at >= started_at AND next_retry_at IS NULL)",
            name="ck_delivery_attempts_timestamp_invariants",
        ),
    )

    id = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id = mapped_column(Uuid(as_uuid=True), ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    attempt_number = mapped_column(Integer, nullable=False)
    status = mapped_column(String(30), nullable=False, default="processing")
    started_at = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    completed_at = mapped_column(DateTime(timezone=True), nullable=True)
    response_status = mapped_column(Integer, nullable=True)
    error = mapped_column(Text, nullable=True)
    error_code = mapped_column(String(32), nullable=True)
    duration_ms = mapped_column(Integer, nullable=True)
    next_retry_at = mapped_column(DateTime(timezone=True), nullable=True)
    lease_generation = mapped_column(Integer, nullable=False, default=0, server_default="0")


class Destination(Base):
    __tablename__ = "destinations"
    id = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = mapped_column(String(255), nullable=False)
    url = mapped_column(Text, nullable=False)
    enabled = mapped_column(Boolean, nullable=False, default=True)
    active_revision_id = mapped_column(
        Uuid(as_uuid=True), ForeignKey("destination_revisions.id", use_alter=True), nullable=True
    )
    created_at = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class DestinationRevision(Base):
    __tablename__ = "destination_revisions"
    __table_args__ = (UniqueConstraint("destination_id", "revision"),)

    id = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    destination_id = mapped_column(Uuid(as_uuid=True), ForeignKey("destinations.id", ondelete="CASCADE"), nullable=False, index=True)
    revision = mapped_column(Integer, nullable=False)
    name = mapped_column(String(255), nullable=False)
    url = mapped_column(Text, nullable=False)
    enabled = mapped_column(Boolean, nullable=False)
    headers = mapped_column(JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict)
    max_attempts = mapped_column(Integer, nullable=False)
    retry_backoff_base_seconds = mapped_column(Integer, nullable=False, default=2)
    retry_backoff_max_seconds = mapped_column(Integer, nullable=False, default=300)
    signing_key_version = mapped_column(String(128), nullable=True)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class OrderingGroup(Base):
    __tablename__ = "ordering_groups"
    destination_id = mapped_column(Uuid(as_uuid=True), ForeignKey("destinations.id"), primary_key=True)
    ordering_key = mapped_column(String(255), primary_key=True)
    last_position = mapped_column(BigInteger, nullable=False)


class DestinationDelivery(Base):
    __tablename__ = "destination_deliveries"
    __table_args__ = (
        UniqueConstraint("event_id", "destination_id"),
        UniqueConstraint("destination_id", "ordering_key", "ordering_position"),
        CheckConstraint("(ordering_key IS NULL) = (ordering_position IS NULL)", name="ck_delivery_order_pair"),
        CheckConstraint("ordering_position IS NULL OR ordering_position > 0", name="ck_delivery_order_positive"),
        Index("ix_destination_delivery_order", "destination_id", "ordering_key", "ordering_position",
              postgresql_where=text("status <> 'delivered' AND ordering_released_at IS NULL AND ordering_key IS NOT NULL"),
              sqlite_where=text("status <> 'delivered' AND ordering_released_at IS NULL AND ordering_key IS NOT NULL")),
        Index("uq_destination_active_group", "destination_id", "ordering_key", unique=True,
              postgresql_where=text("status = 'processing' AND ordering_key IS NOT NULL"),
              sqlite_where=text("status = 'processing' AND ordering_key IS NOT NULL")),
        Index("ix_destination_delivery_due", "status", "next_attempt_at", "created_at"),
    )
    id = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id = mapped_column(Uuid(as_uuid=True), ForeignKey("events.id", ondelete="CASCADE"), nullable=False)
    destination_id = mapped_column(Uuid(as_uuid=True), ForeignKey("destinations.id"), nullable=False)
    destination_revision_id = mapped_column(Uuid(as_uuid=True), ForeignKey("destination_revisions.id"), nullable=True)
    headers_snapshot = mapped_column(JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict)
    max_attempts_snapshot = mapped_column(Integer, nullable=False, default=5)
    retry_backoff_base_snapshot = mapped_column(Integer, nullable=False, default=2)
    retry_backoff_max_snapshot = mapped_column(Integer, nullable=False, default=300)
    signing_key_version = mapped_column(String(128), nullable=True)
    target_url = mapped_column(Text, nullable=False)
    ordering_key = mapped_column(String(255), nullable=True)
    ordering_position = mapped_column(BigInteger, nullable=True)
    ordering_released_at = mapped_column(DateTime(timezone=True), nullable=True)
    status = mapped_column(String(30), nullable=False, default="pending")
    attempts = mapped_column(Integer, nullable=False, default=0)
    lease_generation = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at = mapped_column(DateTime(timezone=True), nullable=True)
    processing_started_at = mapped_column(DateTime(timezone=True), nullable=True)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    delivered_at = mapped_column(DateTime(timezone=True), nullable=True)
    last_error = mapped_column(Text, nullable=True)
    error_code = mapped_column(String(32), nullable=True)
    event = relationship(Event)

    @property
    def event_type(self):
        return self.event.event_type

    @property
    def payload(self):
        return self.event.payload

    @property
    def traceparent(self):
        return self.event.traceparent


class DestinationAttempt(Base):
    __tablename__ = "destination_attempts"
    __table_args__ = (UniqueConstraint("delivery_id", "attempt_number"),)
    id = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    delivery_id = mapped_column(Uuid(as_uuid=True), ForeignKey("destination_deliveries.id", ondelete="CASCADE"), nullable=False, index=True)
    event_id = synonym("delivery_id")
    attempt_number = mapped_column(Integer, nullable=False)
    lease_generation = mapped_column(Integer, nullable=False, default=0, server_default="0")
    status = mapped_column(String(30), nullable=False, default="processing")
    started_at = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    completed_at = mapped_column(DateTime(timezone=True), nullable=True)
    response_status = mapped_column(Integer, nullable=True)
    error = mapped_column(Text, nullable=True)
    error_code = mapped_column(String(32), nullable=True)
    duration_ms = mapped_column(Integer, nullable=True)
    next_retry_at = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        CheckConstraint(
            "action IN ('event.replayed', 'ordering.predecessor_released', 'destination.created', 'destination.updated', "
            "'destination.deleted', 'secret.rotated', 'api_key.revoked')",
            name="ck_audit_logs_action",
        ),
        Index("ix_audit_logs_occurred_at_id", text("occurred_at DESC"), "id"),
        Index("ix_audit_logs_resource", "resource_type", "resource_id"),
    )

    id = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    occurred_at = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    action = mapped_column(String(64), nullable=False)
    resource_type = mapped_column(String(64), nullable=False)
    resource_id = mapped_column(String(255), nullable=False)
    actor_id = mapped_column(String(255), nullable=True)
    request_id = mapped_column(String(64), nullable=True)
    audit_metadata = mapped_column(
        "metadata", JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict
    )
