import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    CHAR,
    CheckConstraint,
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
from sqlalchemy.orm import mapped_column
from sqlalchemy.types import Uuid

from app.db.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        CheckConstraint(
            "(status = 'pending' AND processing_started_at IS NULL AND next_attempt_at IS NULL AND delivered_at IS NULL) "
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


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        CheckConstraint(
            "action IN ('event.replayed', 'destination.created', 'destination.updated', "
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


class AuditCheckpoint(Base):
    """Append-only metadata for externally signed Ed25519 audit-log checkpoints."""

    __tablename__ = "audit_checkpoints"
    __table_args__ = (
        UniqueConstraint("seq_start", "seq_end", name="uq_audit_checkpoints_seq_range"),
        CheckConstraint("seq_start > 0", name="ck_audit_checkpoints_seq_start"),
        CheckConstraint("seq_end >= seq_start", name="ck_audit_checkpoints_seq_end"),
        CheckConstraint(
            "row_count = seq_end - seq_start + 1",
            name="ck_audit_checkpoints_row_count",
        ),
        CheckConstraint("length(head_hash) = 64", name="ck_audit_checkpoints_head_hash"),
        CheckConstraint(
            "prev_checkpoint_hash IS NULL OR length(prev_checkpoint_hash) = 64",
            name="ck_audit_checkpoints_prev_hash",
        ),
        CheckConstraint(
            "length(manifest_hash) = 64", name="ck_audit_checkpoints_manifest_hash"
        ),
        CheckConstraint("length(key_id) = 64", name="ck_audit_checkpoints_key_id"),
        CheckConstraint("length(signature) > 0", name="ck_audit_checkpoints_signature"),
        Index("ix_audit_checkpoints_seq_end", text("seq_end DESC")),
    )

    checkpoint_id = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    seq_start = mapped_column(BigInteger, nullable=False)
    seq_end = mapped_column(BigInteger, nullable=False)
    row_count = mapped_column(BigInteger, nullable=False)
    head_hash = mapped_column(CHAR(64), nullable=False)
    prev_checkpoint_hash = mapped_column(CHAR(64), nullable=True)
    manifest_hash = mapped_column(CHAR(64), nullable=False, unique=True)
    key_id = mapped_column(CHAR(64), nullable=False)
    signature = mapped_column(Text, nullable=False)
    created_at = mapped_column(DateTime(timezone=True), nullable=False)
    recorded_at = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
