import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.trace import SpanKind
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError
from sqlalchemy import String, and_, cast, func, or_, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app import telemetry
from app.auth import TenantPrincipal
from app.delivery.errors import DeliveryErrorCode
from app.db.database import get_db
from app.db.models import ApiCredential, AuditLog, DataJob, DeliveryAttempt, Event, LEGACY_TENANT_ID, Tenant
from app.integrity import payload_sha256, verify_payload
from app.json_equality import json_equal
from app.metrics import (
    EVENTS_INGESTED_TOTAL,
    EVENTS_REPLAYED_TOTAL,
    HTTP_REQUESTS_TOTAL,
    HTTP_REQUEST_DURATION_SECONDS,
    metrics_access_mode,
    metrics_enabled,
    render_metrics,
)
from app.receiver.console_api import create_console_router
from app.receiver.errors import (
    ErrorEnvelope,
    install_error_openapi_schema,
    register_error_handlers,
    resolve_request_id,
)
from app.receiver.schema_api import (
    MAX_VERSION,
    SCHEMA_ID_PATTERN,
    create_schema_router,
    validate_against_schema,
)
from app.settings import get_settings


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


_settings = get_settings()

handler = logging.StreamHandler()
handler.setFormatter(JsonFormatter())
logging.basicConfig(level=_settings.log_level, handlers=[handler])
logger = logging.getLogger("relaygrid.api")
MAX_EVENT_PAYLOAD_BYTES = _settings.api.max_event_payload_bytes

IDEMPOTENCY_KEY_PATTERN = r"[A-Za-z0-9._:-]{1,255}"

TRUTHY_VALUES = {"1", "true", "yes", "on"}


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in TRUTHY_VALUES


def auth_disabled() -> bool:
    return _env_flag("RELAYGRID_AUTH_DISABLED", default=False)


def test_webhook_enabled() -> bool:
    return _env_flag("ENABLE_TEST_WEBHOOK", default=False)


def validate_auth_config() -> None:
    raw_key = os.getenv("RELAYGRID_API_KEY")
    if raw_key is not None and not raw_key.strip():
        if raw_key == "" and auth_disabled():
            return
        raise RuntimeError(
            "RELAYGRID_API_KEY cannot be empty or whitespace. "
            "Set a non-empty key or explicitly set RELAYGRID_AUTH_DISABLED=true for local development."
        )
    if not raw_key and not auth_disabled():
        raise RuntimeError(
            "RELAYGRID_API_KEY must be set unless RELAYGRID_AUTH_DISABLED=true is explicitly enabled for local development."
        )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    validate_auth_config()
    if auth_disabled() and not os.getenv("RELAYGRID_API_KEY"):
        logger.warning("auth_disabled_local_mode")
    yield


telemetry.start("relaygrid-api")
app = FastAPI(
    title="RelayGrid",
    description="Durable webhook event ingestion and delivery",
    version="0.2.0",
    lifespan=lifespan,
    telemetry={
        # An exporter of its own would send every attribute.
        "auto_configure": False,
        # Health checks would be most of the traces.
        "exclude": lambda scope: scope.get("path") in ("/health", "/ready"),
        "logs": False,
        "metrics": False,
        "operation_spans": False,
    },
)
cors_origins = list(_settings.api.cors_origins)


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


class MetricsMiddleware:
    def __init__(self, application):
        self.application = application

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not metrics_enabled():
            await self.application(scope, receive, send)
            return
        started = time.monotonic()
        status_code = 500
        method = scope.get("method", "UNKNOWN")

        async def send_with_status(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        try:
            await self.application(scope, receive, send_with_status)
        finally:
            route = scope.get("route")
            route_path = getattr(route, "path", None) or "unmatched"
            duration = max(0.0, time.monotonic() - started)
            HTTP_REQUESTS_TOTAL.labels(
                method=method,
                route=route_path,
                status_code=str(status_code),
            ).inc()
            HTTP_REQUEST_DURATION_SECONDS.labels(
                method=method,
                route=route_path,
            ).observe(duration)
            state = scope.get("state", {})
            if (
                method == "POST"
                and route_path == "/v1/events"
                and not state.get("ingestion_metric_recorded")
            ):
                if 400 <= status_code < 500:
                    EVENTS_INGESTED_TOTAL.labels(outcome="rejected").inc()
                elif status_code >= 500:
                    EVENTS_INGESTED_TOTAL.labels(outcome="error").inc()


app.add_middleware(MetricsMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["Content-Type", "Idempotency-Key", "X-API-Key", "X-Admin-Key", "X-Request-ID"],
    expose_headers=["X-Request-ID"],
)


EventStatus = Literal["pending", "processing", "retry_scheduled", "delivered", "failed"]


class AuditAction(str, Enum):
    EVENT_REPLAYED = "event.replayed"
    DESTINATION_CREATED = "destination.created"
    DESTINATION_UPDATED = "destination.updated"
    DESTINATION_DELETED = "destination.deleted"
    SECRET_ROTATED = "secret.rotated"
    API_KEY_REVOKED = "api_key.revoked"
    DATA_EXPORT_REQUESTED = "data.export.requested"
    DATA_EXPORT_COMPLETED = "data.export.completed"
    DATA_EXPORT_FAILED = "data.export.failed"
    DATA_DELETE_REQUESTED = "data.delete.requested"
    DATA_DELETE_COMPLETED = "data.delete.completed"
    DATA_DELETE_FAILED = "data.delete.failed"


AUDIT_METADATA_ALLOWLIST = {
    AuditAction.EVENT_REPLAYED: frozenset({"original_event_id", "replayed_event_id"}),
    AuditAction.DESTINATION_CREATED: frozenset(),
    AuditAction.DESTINATION_UPDATED: frozenset(),
    AuditAction.DESTINATION_DELETED: frozenset(),
    AuditAction.SECRET_ROTATED: frozenset(),
    AuditAction.API_KEY_REVOKED: frozenset(),
    AuditAction.DATA_EXPORT_REQUESTED: frozenset(),
    AuditAction.DATA_EXPORT_COMPLETED: frozenset({"event_count", "attempt_count"}),
    AuditAction.DATA_EXPORT_FAILED: frozenset({"failure_code"}),
    AuditAction.DATA_DELETE_REQUESTED: frozenset(),
    AuditAction.DATA_DELETE_COMPLETED: frozenset({"event_count", "attempt_count"}),
    AuditAction.DATA_DELETE_FAILED: frozenset({"failure_code"}),
}


register_error_handlers(app)
install_error_openapi_schema(app)


class EventCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    event_type: str = Field(min_length=1, max_length=255)
    payload: dict[str, Any]
    schema_id: str | None = Field(default=None, pattern=SCHEMA_ID_PATTERN)
    schema_version: int | None = Field(default=None, ge=1, le=MAX_VERSION)

    @model_validator(mode="after")
    def version_needs_schema(self):
        if self.schema_version is not None and self.schema_id is None:
            raise PydanticCustomError(
                "schema_id_required", "schema_version requires schema_id"
            )
        return self

    @field_validator("payload")
    @classmethod
    def enforce_payload_size(cls, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            encoded = json.dumps(
                payload,
                allow_nan=False,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except ValueError as exc:
            raise PydanticCustomError(
                "invalid_json_number",
                "Payload must contain only RFC 8259 JSON values (NaN and Infinity are not allowed)",
            ) from exc
        if len(encoded) > MAX_EVENT_PAYLOAD_BYTES:
            raise PydanticCustomError(
                "payload_too_large",
                "Event payload exceeds configured size limit",
            )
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
    error_code: DeliveryErrorCode | None = None
    request_id: str | None = None
    schema_id: str | None = None
    schema_version: int | None = None
    payload_sha256: str | None = None
    # None for events stored without a digest.
    integrity_verified: bool | None = None


def event_response(event: Event) -> EventResponse:
    response = EventResponse.model_validate(event)
    response.integrity_verified = verify_payload(event.payload, event.payload_sha256)
    return response


class EventPage(BaseModel):
    items: list[EventResponse]
    total: int
    limit: int
    offset: int
    has_more: bool = False
    next_cursor: str | None = None


class AuditLogResponse(BaseModel):
    id: UUID
    occurred_at: datetime
    action: AuditAction
    resource_type: str
    resource_id: str
    actor_id: str | None
    request_id: str | None
    metadata: dict[str, str]


class AuditLogPage(BaseModel):
    items: list[AuditLogResponse]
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
    error_code: DeliveryErrorCode | None
    duration_ms: int | None
    next_retry_at: datetime | None


class TenantCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=128)


class TenantCredentialResponse(BaseModel):
    tenant_id: UUID
    tenant_name: str
    credential_id: UUID
    api_key: str
    key_prefix: str
    created_at: datetime


class LegalHoldUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class DataJobCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["export", "delete"]
    confirm_delete: bool = False


class DataJobResponse(BaseModel):
    id: UUID
    kind: Literal["export", "delete"]
    status: Literal["pending", "processing", "completed", "failed", "expired"]
    resources_processed: dict[str, int]
    artifact_sha256: str | None
    artifact_bytes: int | None
    expires_at: datetime | None
    failure_code: str | None
    created_at: datetime
    updated_at: datetime
    artifact_url: str | None = None


SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1


def hash_api_key(raw_key: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        raw_key.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=32,
    )
    return f"scrypt${salt.hex()}${derived.hex()}"


def verify_api_key(raw_key: str, stored_hash: str) -> bool:
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "scrypt":
        return False
    salt = bytes.fromhex(parts[1])
    expected = bytes.fromhex(parts[2])
    actual = hashlib.scrypt(
        raw_key.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=len(expected),
    )
    return hmac.compare_digest(actual, expected)


async def require_api_key(
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> TenantPrincipal:
    expected = os.getenv("RELAYGRID_API_KEY")
    if x_api_key is not None and expected is not None and expected.strip() and hmac.compare_digest(
        x_api_key.encode("utf-8"), expected.encode("utf-8")
    ):
        return TenantPrincipal(tenant_id=LEGACY_TENANT_ID, legacy=True)
    if x_api_key is not None:
        prefix = x_api_key[:12]
        candidates = db.scalars(
            select(ApiCredential).where(
                ApiCredential.key_prefix == prefix,
                ApiCredential.revoked_at.is_(None),
            )
        ).all()
        for credential in candidates:
            if verify_api_key(x_api_key, credential.key_hash):
                return TenantPrincipal(tenant_id=credential.tenant_id, credential_id=credential.id)
    if auth_disabled() and expected in (None, ""):
        return TenantPrincipal(tenant_id=LEGACY_TENANT_ID, legacy=True)
    raise HTTPException(status_code=401, detail="Invalid or missing API key")


async def require_admin_key(x_admin_key: str | None = Header(default=None, alias="X-Admin-Key")) -> None:
    expected = os.getenv("RELAYGRID_ADMIN_API_KEY")
    if not expected or x_admin_key is None or not hmac.compare_digest(
        x_admin_key.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Invalid or missing admin key")


def principal_tenant_id(principal: TenantPrincipal | None) -> UUID:
    """Use legacy tenant identity for direct unit-level endpoint calls."""
    return principal.tenant_id if principal is not None else LEGACY_TENANT_ID


def request_id_for(request: Request) -> str:
    return resolve_request_id(request)


def idempotent_event_matches(existing: Event, event_data: EventCreate) -> bool:
    return (
        existing.event_type == event_data.event_type
        and json_equal(existing.payload, event_data.payload)
        and existing.schema_id == event_data.schema_id
        # A retry that names no version keeps the one the event was accepted with.
        and event_data.schema_version in (None, existing.schema_version)
    )


def make_audit_log(
    *,
    action: AuditAction,
    resource_type: str,
    resource_id: str,
    request_id: str | None,
    metadata: dict[str, str] | None = None,
    tenant_id: UUID = LEGACY_TENANT_ID,
) -> AuditLog:
    """Build an audit row after validating the action's safe metadata keys."""
    details = metadata or {}
    allowed_keys = AUDIT_METADATA_ALLOWLIST[action]
    if not set(details).issubset(allowed_keys):
        raise ValueError("audit metadata contains an unsupported field")
    if any(not isinstance(value, str) or len(value) > 255 for value in details.values()):
        raise ValueError("audit metadata values must be bounded strings")
    if len(resource_type) > 64 or len(resource_id) > 255:
        raise ValueError("audit resource identity exceeds its storage limit")
    if action is AuditAction.EVENT_REPLAYED:
        try:
            UUID(resource_id)
            for value in details.values():
                UUID(value)
        except ValueError as exc:
            raise ValueError("event replay audit metadata may contain only event IDs") from exc
    return AuditLog(
        action=action.value,
        tenant_id=tenant_id,
        resource_type=resource_type,
        resource_id=resource_id,
        actor_id=None,
        request_id=request_id,
        audit_metadata=details,
    )


def save_event(
    db: Session,
    event: Event,
    replay_of: Event | None = None,
    audit_log: AuditLog | None = None,
) -> None:
    """Store the event with the trace that its deliveries will continue."""
    links = telemetry.links(replay_of.traceparent) if replay_of else []
    with telemetry.span("relaygrid.accept", SpanKind.PRODUCER, links=links) as span:
        event.traceparent = telemetry.traceparent()
        db.add(event)
        if audit_log is not None:
            db.add(audit_log)
        db.commit()
        db.refresh(event)
        span.set_attribute("relaygrid.event.id", str(event.id))


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def data_job_response(job: DataJob) -> DataJobResponse:
    artifact_url = f"/v1/data-jobs/{job.id}/artifact" if job.kind == "export" and job.status == "completed" else None
    return DataJobResponse(
        id=job.id,
        kind=job.kind,
        status=job.status,
        resources_processed=job.resources_processed or {},
        artifact_sha256=job.artifact_sha256,
        artifact_bytes=job.artifact_bytes,
        expires_at=job.expires_at,
        failure_code=job.failure_code,
        created_at=job.created_at,
        updated_at=job.updated_at,
        artifact_url=artifact_url,
    )


@app.post("/v1/admin/tenants", response_model=TenantCredentialResponse, status_code=201)
def create_tenant(
    body: TenantCreateRequest,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin_key),
):
    tenant_id = uuid4()
    tenant = Tenant(id=tenant_id, name=body.name)
    raw_key = f"rgk_{secrets.token_urlsafe(32)}"
    credential = ApiCredential(
        tenant_id=tenant_id,
        key_hash=hash_api_key(raw_key),
        key_prefix=raw_key[:12],
    )
    db.add(tenant)
    try:
        db.flush()
        db.add(credential)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Tenant name already exists") from None
    return TenantCredentialResponse(
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        credential_id=credential.id,
        api_key=raw_key,
        key_prefix=credential.key_prefix,
        created_at=credential.created_at,
    )


@app.put("/v1/admin/tenants/{tenant_id}/legal-hold", status_code=204)
def update_tenant_legal_hold(
    tenant_id: UUID,
    body: LegalHoldUpdate,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin_key),
):
    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    tenant.legal_hold = body.enabled
    db.commit()


@app.post("/v1/admin/credentials/{credential_id}/revoke", status_code=204)
def revoke_api_credential(
    credential_id: UUID,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin_key),
):
    credential = db.get(ApiCredential, credential_id)
    if credential is None:
        raise HTTPException(status_code=404, detail="Credential not found")
    if credential.revoked_at is None:
        credential.revoked_at = datetime.now(timezone.utc)
        db.add(
            make_audit_log(
                action=AuditAction.API_KEY_REVOKED,
                resource_type="api_credential",
                resource_id=str(credential.id),
                request_id=None,
                tenant_id=credential.tenant_id,
            )
        )
        db.commit()


@app.post("/v1/data-jobs", response_model=DataJobResponse, status_code=202)
def create_data_job(
    body: DataJobCreateRequest,
    db: Session = Depends(get_db),
    principal: TenantPrincipal = Depends(require_api_key),
):
    if body.kind == "delete" and not body.confirm_delete:
        raise HTTPException(status_code=422, detail="confirm_delete must be true for deletion jobs")
    tenant = db.get(Tenant, principal.tenant_id)
    if tenant is None and principal.legacy:
        tenant = Tenant(id=LEGACY_TENANT_ID, name="legacy")
        db.add(tenant)
        db.flush()
    if tenant is None:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
    if body.kind == "delete" and tenant.legal_hold:
        raise HTTPException(status_code=409, detail="Tenant data is under legal hold")
    active = db.scalar(
        select(DataJob.id).where(
            DataJob.tenant_id == principal.tenant_id,
            DataJob.status.in_(("pending", "processing")),
        )
    )
    if active is not None:
        raise HTTPException(status_code=409, detail="A data job is already active for this tenant")
    job = DataJob(id=uuid4(), tenant_id=principal.tenant_id, kind=body.kind, resources_processed={})
    action = AuditAction.DATA_EXPORT_REQUESTED if body.kind == "export" else AuditAction.DATA_DELETE_REQUESTED
    db.add(job)
    db.add(
        make_audit_log(
            action=action,
            resource_type="data_job",
            resource_id=str(job.id),
            request_id=None,
            tenant_id=principal.tenant_id,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="A data job is already active for this tenant") from None
    return data_job_response(job)


@app.get("/v1/data-jobs/{job_id}", response_model=DataJobResponse)
def get_data_job(
    job_id: UUID,
    db: Session = Depends(get_db),
    principal: TenantPrincipal = Depends(require_api_key),
):
    job = db.scalar(select(DataJob).where(DataJob.id == job_id, DataJob.tenant_id == principal.tenant_id))
    if job is None:
        raise HTTPException(status_code=404, detail="Data job not found")
    if job.kind == "export" and job.status == "completed" and job.expires_at and _as_utc(job.expires_at) <= datetime.now(timezone.utc):
        job.status = "expired"
        db.commit()
    return data_job_response(job)


@app.get("/v1/data-jobs/{job_id}/artifact", response_class=FileResponse)
def get_data_job_artifact(
    job_id: UUID,
    db: Session = Depends(get_db),
    principal: TenantPrincipal = Depends(require_api_key),
):
    job = db.scalar(select(DataJob).where(DataJob.id == job_id, DataJob.tenant_id == principal.tenant_id))
    if job is None or job.kind != "export":
        raise HTTPException(status_code=404, detail="Data job not found")
    if job.status != "completed" or job.expires_at is None:
        raise HTTPException(status_code=409, detail="Export artifact is not available")
    if _as_utc(job.expires_at) <= datetime.now(timezone.utc):
        job.status = "expired"
        db.commit()
        raise HTTPException(status_code=410, detail="Export artifact has expired")
    root = Path(os.getenv("DATA_EXPORT_DIRECTORY", "./data-exports")).resolve()
    artifact = Path(job.artifact_path or "").resolve()
    if not artifact.is_relative_to(root) or not artifact.is_file():
        raise HTTPException(status_code=410, detail="Export artifact is not available")
    return FileResponse(
        artifact,
        media_type="application/x-ndjson",
        filename=f"relaygrid-export-{job.id}.ndjson",
        headers={"ETag": f'"sha256-{job.artifact_sha256}"'},
    )


@app.get("/health", responses={503: {"model": ErrorEnvelope}})
def health_check(db: Session = Depends(get_db)):
    try:
        with suppress_instrumentation():
            db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Database unavailable") from None
    return {"status": "healthy", "database": "connected"}


@app.get("/ready", responses={503: {"model": ErrorEnvelope}})
def readiness_check(db: Session = Depends(get_db)):
    try:
        with suppress_instrumentation():
            db.execute(
                text(
                    "SELECT id, event_type, payload, status, attempts, next_attempt_at, "
                    "last_error, created_at, delivered_at, idempotency_key, request_id, "
                    "processing_started_at, traceparent, replay_idempotency_key, "
                    "replay_source_id, payload_sha256, schema_id, schema_version "
                    "FROM events LIMIT 1"
                )
            )
            db.execute(
                text(
                    "SELECT id, event_id, attempt_number, status, started_at, completed_at, "
                    "response_status, error, duration_ms, next_retry_at FROM delivery_attempts LIMIT 1"
                )
            )
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Database schema unavailable") from None
    return {"status": "ready"}


@app.get("/metrics")
def metrics_endpoint(x_api_key: str | None = Header(default=None)):
    # Denied requests get the same non-revealing 404 as an unknown route:
    # no metrics content and no hint that the endpoint exists.
    if not metrics_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    mode = metrics_access_mode()
    if mode == "disabled":
        raise HTTPException(status_code=404, detail="Not Found")
    if mode == "api_key":
        expected = os.getenv("RELAYGRID_API_KEY") or ""
        if (
            not expected.strip()
            or x_api_key is None
            or not hmac.compare_digest(x_api_key.encode("utf-8"), expected.encode("utf-8"))
        ):
            raise HTTPException(status_code=404, detail="Not Found")
    payload, content_type = render_metrics()
    return Response(content=payload, media_type=content_type)


@app.post(
    "/v1/events",
    response_model=EventResponse,
    status_code=202,
    responses={
        401: {"model": ErrorEnvelope},
        409: {"model": ErrorEnvelope},
        413: {"model": ErrorEnvelope},
        422: {"model": ErrorEnvelope},
    },
)
def create_event(
    event_data: EventCreate,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
    principal: TenantPrincipal = Depends(require_api_key),
):
    tenant_id = principal_tenant_id(principal)

    def record_ingestion(outcome: str) -> None:
        request.state.ingestion_metric_recorded = True
        if metrics_enabled():
            EVENTS_INGESTED_TOTAL.labels(outcome=outcome).inc()

    def reuse(existing: Event) -> EventResponse:
        fields = {"event_id": str(existing.id), "request_id": request_id}
        if not idempotent_event_matches(existing, event_data):
            record_ingestion("conflict")
            logger.warning("event_idempotency_conflict", extra={"fields": fields})
            raise HTTPException(
                status_code=409,
                detail="Idempotency key already used with a different event payload",
            )
        response.status_code = 200
        record_ingestion("duplicate")
        logger.info("event_duplicate", extra={"fields": fields})
        return event_response(existing)

    request_id = request_id_for(request)
    response.headers["X-Request-ID"] = request_id
    if idempotency_key is not None and not re.fullmatch(IDEMPOTENCY_KEY_PATTERN, idempotency_key):
        record_ingestion("rejected")
        raise HTTPException(status_code=422, detail="Invalid Idempotency-Key")
    if idempotency_key:
        existing = db.scalar(
            select(Event).where(Event.tenant_id == tenant_id, Event.idempotency_key == idempotency_key)
        )
        if existing:
            return reuse(existing)

    schema_version = None
    if event_data.schema_id is not None:
        schema_version = validate_against_schema(
            db, event_data.schema_id, event_data.schema_version, event_data.payload
        )
    event = Event(
        tenant_id=tenant_id,
        schema_id=event_data.schema_id,
        schema_version=schema_version,
        event_type=event_data.event_type,
        payload=event_data.payload,
        idempotency_key=idempotency_key,
        request_id=request_id,
        payload_sha256=payload_sha256(event_data.payload),
    )
    try:
        save_event(db, event)
    except IntegrityError:
        db.rollback()
        if idempotency_key:
            existing = db.scalar(
                select(Event).where(Event.tenant_id == tenant_id, Event.idempotency_key == idempotency_key)
            )
            if existing:
                return reuse(existing)
        record_ingestion("error")
        logger.exception("event_persist_failed", extra={"fields": {"request_id": request_id}})
        raise HTTPException(status_code=500, detail="Failed to persist event") from None
    except SQLAlchemyError:
        db.rollback()
        record_ingestion("error")
        logger.exception("event_persist_failed", extra={"fields": {"request_id": request_id}})
        raise HTTPException(status_code=500, detail="Failed to persist event") from None

    record_ingestion("accepted")
    logger.info("event_accepted", extra={"fields": {"event_id": str(event.id), "request_id": request_id}})
    return event_response(event)


def _normalize_event_timestamp(value: datetime | None, field_name: str) -> datetime | None:
    """Require timezone-aware timestamps and normalize them to UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "type": "value_error",
                    "loc": ["query", field_name],
                    "msg": "Timezone-aware timestamp required",
                }
            ],
        )
    return value.astimezone(timezone.utc)


def _encode_cursor(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, default=str).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(token: str) -> dict:
    try:
        padded = token + "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded.encode())
        value = json.loads(raw)
    except Exception as exc:
        raise HTTPException(
            status_code=422,
            detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}],
        ) from exc
    if not isinstance(value, dict):
        raise HTTPException(
            status_code=422,
            detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}],
        )
    return value


@app.get(
    "/v1/events",
    response_model=EventPage,
    responses={401: {"model": ErrorEnvelope}, 422: {"model": ErrorEnvelope}},
)
def list_events(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status: EventStatus | None = Query(default=None),
    event_type: str | None = Query(default=None, min_length=1, max_length=255),
    q: Annotated[str | None, Query(max_length=255)] = None,
    created_after: Annotated[datetime | None, Query()] = None,
    created_before: Annotated[datetime | None, Query()] = None,
    sort: Annotated[Literal["newest", "oldest", "attempts_desc"], Query()] = "newest",
    cursor: Annotated[str | None, Query()] = None,
    db: Session = Depends(get_db),
    principal: TenantPrincipal = Depends(require_api_key),
):
    tenant_id = principal_tenant_id(principal)
    created_after = _normalize_event_timestamp(created_after, "created_after")
    created_before = _normalize_event_timestamp(created_before, "created_before")
    if created_after is not None and created_before is not None and created_after > created_before:
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "type": "value_error",
                    "loc": ["query"],
                    "msg": "created_after must not be later than created_before",
                }
            ],
        )
    current_filters = {
        "status": status,
        "event_type": event_type,
        "q": (q.strip() if q and q.strip() else None),
        "created_after": created_after.isoformat() if created_after is not None else None,
        "created_before": created_before.isoformat() if created_before is not None else None,
    }

    cursor_payload = None
    if cursor is not None:
        cursor_payload = _decode_cursor(cursor)
        if cursor_payload.get("v") != 1:
            raise HTTPException(
                status_code=422,
                detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}],
            )
        if cursor_payload.get("sort") != sort:
            raise HTTPException(
                status_code=422,
                detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Cursor does not match sort"}],
            )
        cursor_filters = cursor_payload.get("filters")
        if not isinstance(cursor_filters, dict) or cursor_filters != current_filters:
            raise HTTPException(
                status_code=422,
                detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Cursor does not match filters"}],
            )
        if not isinstance(cursor_payload.get("last"), dict):
            raise HTTPException(
                status_code=422,
                detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}],
            )

    query = select(Event).where(Event.tenant_id == tenant_id)
    count_query = select(func.count()).select_from(Event).where(Event.tenant_id == tenant_id)
    if status:
        query = query.where(Event.status == status)
        count_query = count_query.where(Event.status == status)
    if event_type:
        query = query.where(Event.event_type == event_type)
        count_query = count_query.where(Event.event_type == event_type)
    if q and q.strip():
        escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        predicate = or_(
            Event.event_type.ilike(pattern, escape="\\"),
            Event.request_id.ilike(pattern, escape="\\"),
            cast(Event.id, String).ilike(pattern, escape="\\"),
        )
        query = query.where(predicate)
        count_query = count_query.where(predicate)
    if created_after is not None:
        query = query.where(Event.created_at >= created_after)
        count_query = count_query.where(Event.created_at >= created_after)
    if created_before is not None:
        query = query.where(Event.created_at <= created_before)
        count_query = count_query.where(Event.created_at <= created_before)

    if cursor_payload is not None:
        last = cursor_payload["last"]
        try:
            if sort in ("newest", "oldest"):
                last_created = datetime.fromisoformat(last["created_at"])
                last_id = UUID(last["id"])
            else:
                last_attempts = int(last["attempts"])
                last_created = datetime.fromisoformat(last["created_at"])
                last_id = UUID(last["id"])
        except (KeyError, ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=422,
                detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}],
            ) from exc

        if sort == "newest":
            query = query.where(
                or_(Event.created_at < last_created, and_(Event.created_at == last_created, Event.id < last_id))
            )
        elif sort == "oldest":
            query = query.where(
                or_(Event.created_at > last_created, and_(Event.created_at == last_created, Event.id > last_id))
            )
        elif sort == "attempts_desc":
            query = query.where(
                or_(
                    Event.attempts < last_attempts,
                    and_(
                        Event.attempts == last_attempts,
                        or_(Event.created_at < last_created, and_(Event.created_at == last_created, Event.id < last_id)),
                    ),
                )
            )

    if sort == "oldest":
        ordering = (Event.created_at.asc(), Event.id.asc())
    elif sort == "attempts_desc":
        ordering = (Event.attempts.desc(), Event.created_at.desc(), Event.id.desc())
    else:
        ordering = (Event.created_at.desc(), Event.id.desc())

    fetch_limit = limit + 1
    fetch_offset = 0 if cursor_payload is not None else offset
    rows = db.scalars(query.order_by(*ordering).limit(fetch_limit).offset(fetch_offset)).all()
    has_more = len(rows) > limit
    page_rows = list(rows[:limit])

    next_cursor = None
    if has_more and page_rows:
        last_event = page_rows[-1]
        if sort in ("newest", "oldest"):
            last_payload = {"created_at": last_event.created_at.isoformat(), "id": str(last_event.id)}
        else:
            last_payload = {
                "attempts": last_event.attempts,
                "created_at": last_event.created_at.isoformat(),
                "id": str(last_event.id),
            }
        next_cursor = _encode_cursor(
            {"v": 1, "sort": sort, "filters": current_filters, "last": last_payload}
        )

    return EventPage(
        items=[event_response(event) for event in page_rows],
        total=db.scalar(count_query) or 0,
        limit=limit,
        offset=offset,
        has_more=has_more,
        next_cursor=next_cursor,
    )


@app.get(
    "/v1/events/{event_id}",
    response_model=EventResponse,
    responses={401: {"model": ErrorEnvelope}, 404: {"model": ErrorEnvelope}},
)
def get_event(
    event_id: UUID,
    db: Session = Depends(get_db),
    principal: TenantPrincipal = Depends(require_api_key),
):
    tenant_id = principal_tenant_id(principal)
    event = db.scalar(select(Event).where(Event.id == event_id, Event.tenant_id == tenant_id))
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")
    return event_response(event)


@app.get(
    "/v1/events/{event_id}/attempts",
    response_model=list[AttemptResponse],
    responses={401: {"model": ErrorEnvelope}, 404: {"model": ErrorEnvelope}},
)
def list_attempts(
    event_id: UUID,
    db: Session = Depends(get_db),
    principal: TenantPrincipal = Depends(require_api_key),
):
    tenant_id = principal_tenant_id(principal)
    if db.scalar(select(Event.id).where(Event.id == event_id, Event.tenant_id == tenant_id)) is None:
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
            error_code=attempt.error_code,
            duration_ms=attempt.duration_ms,
            next_retry_at=attempt.next_retry_at,
        )
        for attempt in attempts
    ]


@app.get(
    "/v1/audit-logs",
    response_model=AuditLogPage,
    responses={401: {"model": ErrorEnvelope}, 422: {"model": ErrorEnvelope}},
)
def list_audit_logs(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    action: AuditAction | None = Query(default=None),
    resource_id: Annotated[str | None, Query(max_length=255)] = None,
    occurred_after: datetime | None = Query(default=None),
    occurred_before: datetime | None = Query(default=None),
    db: Session = Depends(get_db),
    principal: TenantPrincipal = Depends(require_api_key),
):
    tenant_id = principal_tenant_id(principal)
    query = select(AuditLog).where(AuditLog.tenant_id == tenant_id)
    count_query = select(func.count()).select_from(AuditLog).where(AuditLog.tenant_id == tenant_id)
    if action is not None:
        query = query.where(AuditLog.action == action.value)
        count_query = count_query.where(AuditLog.action == action.value)
    if resource_id is not None:
        query = query.where(AuditLog.resource_id == resource_id)
        count_query = count_query.where(AuditLog.resource_id == resource_id)
    if occurred_after is not None:
        query = query.where(AuditLog.occurred_at >= occurred_after)
        count_query = count_query.where(AuditLog.occurred_at >= occurred_after)
    if occurred_before is not None:
        query = query.where(AuditLog.occurred_at <= occurred_before)
        count_query = count_query.where(AuditLog.occurred_at <= occurred_before)

    records = db.scalars(
        query.order_by(AuditLog.occurred_at.desc(), AuditLog.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return AuditLogPage(
        items=[
            AuditLogResponse(
                id=record.id,
                occurred_at=record.occurred_at,
                action=record.action,
                resource_type=record.resource_type,
                resource_id=record.resource_id,
                actor_id=record.actor_id,
                request_id=record.request_id,
                metadata=record.audit_metadata,
            )
            for record in records
        ],
        total=db.scalar(count_query) or 0,
        limit=limit,
        offset=offset,
    )


@app.post(
    "/v1/events/{event_id}/replay",
    response_model=EventResponse,
    status_code=202,
    responses={401: {"model": ErrorEnvelope}, 404: {"model": ErrorEnvelope}},
)
def replay_event(
    event_id: UUID,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    principal: TenantPrincipal = Depends(require_api_key),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    tenant_id = principal_tenant_id(principal)

    def record_replay(outcome: str) -> None:
        if metrics_enabled():
            EVENTS_REPLAYED_TOTAL.labels(outcome=outcome).inc()

    def find_replay() -> Event | None:
        return db.scalar(select(Event).where(Event.replay_idempotency_key == idempotency_key))

    def reuse(existing: Event) -> EventResponse:
        fields = {"event_id": str(existing.id), "request_id": request_id}
        if existing.replay_source_id != event_id:
            record_replay("conflict")
            logger.warning("event_idempotency_conflict", extra={"fields": fields})
            raise HTTPException(
                status_code=409,
                detail="Idempotency key already used to replay a different event",
            )
        response.status_code = 200
        record_replay("duplicate")
        logger.info("event_duplicate", extra={"fields": fields})
        return event_response(existing)

    request_id = request_id_for(request)
    response.headers["X-Request-ID"] = request_id
    if idempotency_key is not None:
        if not re.fullmatch(IDEMPOTENCY_KEY_PATTERN, idempotency_key):
            record_replay("rejected")
            raise HTTPException(status_code=422, detail="Invalid Idempotency-Key")

        # Check before loading the source event, which retention may have deleted.
        if existing := find_replay():
            return reuse(existing)

    original = db.scalar(select(Event).where(Event.id == event_id, Event.tenant_id == tenant_id))
    if original is None:
        record_replay("not_found")
        raise HTTPException(status_code=404, detail="Event not found")

    # Verify the original payload before creating a replay.
    if verify_payload(original.payload, original.payload_sha256) is False:
        logger.error(
            "payload_integrity_mismatch",
            extra={"fields": {"event_id": str(original.id), "request_id": request_id}},
        )
        raise HTTPException(
            status_code=500,
            detail="payload_integrity_mismatch",
            headers={"X-Request-ID": request_id},
        )

    replay = Event(
        id=uuid4(),
        tenant_id=tenant_id,
        event_type=original.event_type,
        payload=original.payload,
        request_id=request_id,
        replay_idempotency_key=idempotency_key,
        replay_source_id=event_id if idempotency_key else None,
        # Preserve payload integrity metadata.
        payload_sha256=original.payload_sha256 or payload_sha256(original.payload),
        # Preserve the original schema validation record.
        schema_id=original.schema_id,
        schema_version=original.schema_version,
    )

    audit_log = make_audit_log(
        action=AuditAction.EVENT_REPLAYED,
        resource_type="event",
        resource_id=str(original.id),
        request_id=request_id,
        metadata={
            "original_event_id": str(original.id),
            "replayed_event_id": str(replay.id),
        },
        tenant_id=tenant_id,
    )

    try:
        save_event(db, replay, replay_of=original, audit_log=audit_log)
    except IntegrityError:
        db.rollback()
        if idempotency_key and (existing := find_replay()):
            return reuse(existing)

        logger.exception(
            "event_persist_failed",
            extra={"fields": {"request_id": request_id}},
        )
        raise HTTPException(status_code=500, detail="Failed to persist event") from None
    except SQLAlchemyError:
        db.rollback()
        logger.exception("event_persist_failed", extra={"fields": {"request_id": request_id}})
        raise HTTPException(status_code=500, detail="Failed to persist event") from None
    record_replay("accepted")
    return event_response(replay)

@app.post("/webhooks/test")
def test_webhook(payload: dict[str, Any]):
    if not test_webhook_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    return {"received": True, "message": "Webhook successfully delivered"}


app.include_router(create_schema_router(require_api_key))
app.include_router(
    create_console_router(
        auth_dependency=require_api_key,
        test_webhook_flag=test_webhook_enabled,
    )
)
