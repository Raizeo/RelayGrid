"""Schema registry endpoints, and the lookup that ingestion uses."""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime
from typing import Annotated, Any, Callable, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from pydantic_core import PydanticCustomError
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.db.models import (
    EventSchemaActivation,
    EventSchemaBinding,
    EventSchemaDeprecation,
    EventSchemaVersion,
    utcnow,
)
from app.receiver.errors import ErrorEnvelope
from app.schemas import breaking_changes, check_document, payload_errors

logger = logging.getLogger("relaygrid.api")

SCHEMA_ID_PATTERN = r"^[A-Za-z0-9._:-]{1,255}$"
MAX_VERSION = 2**31 - 1
SCHEMA_WARNING_HEADER = "X-RelayGrid-Schema-Warning"

EnforcementMode = Literal["enforced", "audit_only"]


class SchemaCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_id: str = Field(pattern=SCHEMA_ID_PATTERN)
    document: dict[str, Any]

    @field_validator("document")
    @classmethod
    def supported_document(cls, document: dict[str, Any]) -> dict[str, Any]:
        check_document(document)
        return document


class SchemaResponse(BaseModel):
    schema_id: str
    version: int
    document: dict[str, Any]
    status: Literal["draft", "active", "superseded"]
    created_at: datetime
    deprecated_at: datetime | None = None
    sunset_at: datetime | None = None
    replacement_version: int | None = None


class SchemaPage(BaseModel):
    items: list[SchemaResponse]
    total: int
    limit: int
    offset: int


class SchemaDeprecate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sunset_at: AwareDatetime | None = None
    replacement_version: int | None = Field(default=None, ge=1, le=MAX_VERSION)

    @field_validator("sunset_at")
    @classmethod
    def future_sunset(cls, sunset_at: datetime | None) -> datetime | None:
        if sunset_at is None:
            return None
        if sunset_at <= utcnow():
            raise PydanticCustomError("sunset_in_past", "sunset_at must be in the future")
        return sunset_at.astimezone(timezone.utc)


class BindingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_id: str = Field(pattern=SCHEMA_ID_PATTERN)
    enforcement_mode: EnforcementMode


class BindingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    event_type: str
    schema_id: str
    enforcement_mode: EnforcementMode
    created_at: datetime
    updated_at: datetime


class BindingPage(BaseModel):
    items: list[BindingResponse]
    total: int
    limit: int
    offset: int


def _advisory_lock(db: Session, kind: str, key: str) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtext(:kind || ':' || current_schema() || ':' || :key))"
            ),
            {"kind": f"relaygrid.{kind}", "key": key},
        )


def _lock(db: Session, schema_id: str) -> None:
    """One writer per schema at a time, until the transaction ends."""
    _advisory_lock(db, "schema", schema_id)


def _latest_activation(db: Session, schema_id: str) -> EventSchemaActivation | None:
    return db.scalar(
        select(EventSchemaActivation)
        .where(EventSchemaActivation.schema_id == schema_id)
        .order_by(EventSchemaActivation.sequence.desc())
        .limit(1)
    )


def _responses(db: Session, records: list[EventSchemaVersion]) -> list[SchemaResponse]:
    activations = db.scalars(
        select(EventSchemaActivation)
        .where(EventSchemaActivation.schema_id.in_({r.schema_id for r in records}))
        .order_by(EventSchemaActivation.sequence)
    ).all()
    active = {a.schema_id: a.version for a in activations}
    activated = {(a.schema_id, a.version) for a in activations}
    deprecated = {
        (d.schema_id, d.version): d
        for d in db.scalars(
            select(EventSchemaDeprecation).where(
                EventSchemaDeprecation.schema_id.in_({r.schema_id for r in records})
            )
        )
    }

    def deprecation_fields(record: EventSchemaVersion) -> dict[str, Any]:
        found = deprecated.get((record.schema_id, record.version))
        if found is None:
            return {}
        return {
            "deprecated_at": found.deprecated_at,
            "sunset_at": found.sunset_at,
            "replacement_version": found.replacement_version,
        }

    return [
        SchemaResponse(
            schema_id=record.schema_id,
            version=record.version,
            document=record.document,
            status=(
                "active"
                if active.get(record.schema_id) == record.version
                else "superseded"
                if (record.schema_id, record.version) in activated
                else "draft"
            ),
            created_at=record.created_at,
            **deprecation_fields(record),
        )
        for record in records
    ]


def _reject(error_type: str, field: str, message: str) -> None:
    raise HTTPException(
        status_code=422,
        detail=[{"type": error_type, "loc": ["body", field], "msg": message}],
    )


def validate_against_schema(
    db: Session, schema_id: str, version: int | None, payload: dict[str, Any]
) -> int:
    """Validate the payload and return the exact version that was used."""
    if version is None:
        current = _latest_activation(db, schema_id)
        if current is None:
            exists = db.scalar(
                select(EventSchemaVersion.version)
                .where(EventSchemaVersion.schema_id == schema_id)
                .limit(1)
            )
            if exists is None:
                _reject("schema_not_found", "schema_id", "Unknown schema")
            _reject("schema_no_active_version", "schema_id", "Schema has no active version")
        version = current.version
    record = db.get(EventSchemaVersion, (schema_id, version))
    if record is None:
        _reject("schema_version_not_found", "schema_version", "Unknown schema version")
    if db.get(EventSchemaActivation, (schema_id, version)) is None:
        _reject(
            "schema_version_inactive",
            "schema_version",
            "Schema version has never been activated",
        )
    if errors := payload_errors(record.document, payload):
        raise HTTPException(status_code=422, detail=errors)
    return version


@dataclass(frozen=True)
class SchemaCheck:
    """What ingestion stores and reports about the schema of an event."""

    schema_id: str | None = None
    schema_version: int | None = None
    from_binding: bool = False
    mode: str | None = None
    # Why an audit_only binding would have refused the event. Never a payload value.
    warning: str | None = None


def check_event_schema(
    db: Session,
    event_type: str,
    schema_id: str | None,
    version: int | None,
    payload: dict[str, Any],
    on_reject: Callable[[], None],
) -> SchemaCheck:
    """Apply the event type's binding, then the schema the producer named."""
    binding = db.get(EventSchemaBinding, event_type)
    if binding is not None and binding.enforcement_mode == "enforced":
        try:
            if schema_id not in (None, binding.schema_id):
                _reject(
                    "schema_binding_mismatch",
                    "schema_id",
                    "The event type is bound to another schema",
                )
            used = validate_against_schema(db, binding.schema_id, version, payload)
        except HTTPException:
            on_reject()
            raise
        return SchemaCheck(binding.schema_id, used, schema_id is None, "enforced")

    used = None
    if schema_id is not None:
        used = validate_against_schema(db, schema_id, version, payload)
    if binding is None:
        return SchemaCheck(schema_id, used)

    warning = None
    if schema_id is None:
        try:
            validate_against_schema(db, binding.schema_id, None, payload)
        except HTTPException as exc:
            warning = (
                "payload_invalid"
                if exc.detail[0]["type"].startswith("schema.")
                else exc.detail[0]["type"]
            )
    elif schema_id != binding.schema_id:
        warning = "schema_binding_mismatch"
    return SchemaCheck(schema_id, used, mode="audit_only", warning=warning)


def _utc(value: datetime) -> datetime:
    """SQLite returns timestamps without a time zone."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def deprecation_headers(db: Session, schema_id: str, version: int) -> dict[str, str]:
    """Deprecation (RFC 9745), Sunset (RFC 8594) and the link to the successor."""
    found = db.get(EventSchemaDeprecation, (schema_id, version))
    if found is None:
        return {}
    headers = {"Deprecation": f"@{int(_utc(found.deprecated_at).timestamp())}"}
    if found.sunset_at is not None:
        sunset = _utc(found.sunset_at).astimezone(timezone.utc)
        headers["Sunset"] = format_datetime(sunset, usegmt=True)
    if found.replacement_version is not None:
        headers["Link"] = (
            f"</v1/schemas/{schema_id}/versions/{found.replacement_version}>; "
            'rel="successor-version"'
        )
    return headers


def _bound_event_type(
    event_type: Annotated[str, Path(min_length=1, max_length=255)],
) -> str:
    # Ingestion strips event types too, so the two always match.
    event_type = event_type.strip()
    if not event_type or "\x00" in event_type:
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "type": "value_error",
                    "loc": ["path", "event_type"],
                    "msg": "Invalid event type",
                }
            ],
        )
    return event_type


def create_schema_router(auth_dependency) -> APIRouter:
    router = APIRouter(
        prefix="/v1/schemas",
        dependencies=[Depends(auth_dependency)],
        responses={401: {"model": ErrorEnvelope}},
    )

    @router.post(
        "",
        response_model=SchemaResponse,
        status_code=201,
        responses={409: {"model": ErrorEnvelope}, 422: {"model": ErrorEnvelope}},
    )
    def create_version(body: SchemaCreate, db: Session = Depends(get_db)):
        _lock(db, body.schema_id)
        latest = db.scalar(
            select(EventSchemaVersion)
            .where(EventSchemaVersion.schema_id == body.schema_id)
            .order_by(EventSchemaVersion.version.desc())
            .limit(1)
        )
        if latest and (problems := breaking_changes(latest.document, body.document)):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Not backward compatible with version {latest.version}: "
                    + "; ".join(problems[:10])
                ),
            )
        record = EventSchemaVersion(
            schema_id=body.schema_id,
            version=latest.version + 1 if latest else 1,
            document=body.document,
        )
        db.add(record)
        db.commit()
        logger.info(
            "schema_version_created",
            extra={"fields": {"schema_id": record.schema_id, "version": record.version}},
        )
        return _responses(db, [record])[0]

    @router.get("", response_model=SchemaPage, responses={422: {"model": ErrorEnvelope}})
    def list_versions(
        schema_id: Annotated[str | None, Query(pattern=SCHEMA_ID_PATTERN)] = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        db: Session = Depends(get_db),
    ):
        query = select(EventSchemaVersion)
        count = select(func.count()).select_from(EventSchemaVersion)
        if schema_id is not None:
            query = query.where(EventSchemaVersion.schema_id == schema_id)
            count = count.where(EventSchemaVersion.schema_id == schema_id)
        records = db.scalars(
            query.order_by(EventSchemaVersion.schema_id, EventSchemaVersion.version)
            .limit(limit)
            .offset(offset)
        ).all()
        return SchemaPage(
            items=_responses(db, records),
            total=db.scalar(count) or 0,
            limit=limit,
            offset=offset,
        )

    @router.post(
        "/{schema_id}/versions/{version}/activate",
        response_model=SchemaResponse,
        responses={404: {"model": ErrorEnvelope}, 422: {"model": ErrorEnvelope}},
    )
    def activate_version(
        schema_id: Annotated[str, Path(pattern=SCHEMA_ID_PATTERN)],
        version: Annotated[int, Path(ge=1, le=MAX_VERSION)],
        db: Session = Depends(get_db),
    ):
        _lock(db, schema_id)
        record = db.get(EventSchemaVersion, (schema_id, version))
        if record is None:
            raise HTTPException(status_code=404, detail="Schema version not found")
        current = _latest_activation(db, schema_id)
        if current is None or current.version != version:
            activation = db.get(EventSchemaActivation, (schema_id, version))
            if activation is None:
                activation = EventSchemaActivation(schema_id=schema_id, version=version)
                db.add(activation)
            activation.sequence = current.sequence + 1 if current else 1
            db.commit()
            logger.info(
                "schema_version_activated",
                extra={"fields": {"schema_id": schema_id, "version": version}},
            )
        return _responses(db, [record])[0]

    @router.post(
        "/{schema_id}/versions/{version}/deprecate",
        response_model=SchemaResponse,
        responses={404: {"model": ErrorEnvelope}, 422: {"model": ErrorEnvelope}},
    )
    def deprecate_version(
        schema_id: Annotated[str, Path(pattern=SCHEMA_ID_PATTERN)],
        version: Annotated[int, Path(ge=1, le=MAX_VERSION)],
        body: Annotated[SchemaDeprecate | None, Body()] = None,
        db: Session = Depends(get_db),
    ):
        body = body or SchemaDeprecate()
        _lock(db, schema_id)
        record = db.get(EventSchemaVersion, (schema_id, version))
        if record is None:
            raise HTTPException(status_code=404, detail="Schema version not found")
        if body.replacement_version == version:
            _reject(
                "replacement_is_deprecated",
                "replacement_version",
                "A version cannot replace itself",
            )
        if body.replacement_version is not None and (
            db.get(EventSchemaVersion, (schema_id, body.replacement_version)) is None
        ):
            _reject(
                "schema_version_not_found", "replacement_version", "Unknown replacement version"
            )
        deprecation = db.get(EventSchemaDeprecation, (schema_id, version))
        if deprecation is None:
            deprecation = EventSchemaDeprecation(schema_id=schema_id, version=version)
            db.add(deprecation)
        # A later call can move the sunset or the replacement. The start date stays.
        deprecation.sunset_at = body.sunset_at
        deprecation.replacement_version = body.replacement_version
        db.commit()
        logger.info(
            "schema_version_deprecated",
            extra={"fields": {"schema_id": schema_id, "version": version}},
        )
        return _responses(db, [record])[0]

    # An event type is free text and can contain a slash.
    @router.put(
        "/bindings/{event_type:path}",
        response_model=BindingResponse,
        responses={422: {"model": ErrorEnvelope}},
    )
    def put_binding(
        event_type: Annotated[str, Depends(_bound_event_type)],
        body: BindingUpdate,
        db: Session = Depends(get_db),
    ):
        # Always in this order. Activation takes only the second one.
        _advisory_lock(db, "binding", event_type)
        _lock(db, body.schema_id)
        exists = db.scalar(
            select(EventSchemaVersion.version)
            .where(EventSchemaVersion.schema_id == body.schema_id)
            .limit(1)
        )
        if exists is None:
            _reject("schema_not_found", "schema_id", "Unknown schema")
        if body.enforcement_mode == "enforced" and _latest_activation(db, body.schema_id) is None:
            _reject("schema_no_active_version", "schema_id", "Schema has no active version")
        binding = db.get(EventSchemaBinding, event_type)
        if binding is None:
            binding = EventSchemaBinding(event_type=event_type)
            db.add(binding)
        binding.schema_id = body.schema_id
        binding.enforcement_mode = body.enforcement_mode
        db.commit()
        logger.info(
            "schema_binding_saved",
            extra={
                "fields": {
                    "schema_id": body.schema_id,
                    "enforcement_mode": body.enforcement_mode,
                }
            },
        )
        return binding

    @router.get(
        "/bindings", response_model=BindingPage, responses={422: {"model": ErrorEnvelope}}
    )
    def list_bindings(
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        db: Session = Depends(get_db),
    ):
        items = db.scalars(
            select(EventSchemaBinding)
            .order_by(EventSchemaBinding.event_type)
            .limit(limit)
            .offset(offset)
        ).all()
        total = db.scalar(select(func.count()).select_from(EventSchemaBinding)) or 0
        return BindingPage(items=items, total=total, limit=limit, offset=offset)

    @router.delete(
        "/bindings/{event_type:path}",
        status_code=204,
        responses={404: {"model": ErrorEnvelope}, 422: {"model": ErrorEnvelope}},
    )
    def delete_binding(
        event_type: Annotated[str, Depends(_bound_event_type)],
        db: Session = Depends(get_db),
    ):
        _advisory_lock(db, "binding", event_type)
        binding = db.get(EventSchemaBinding, event_type)
        if binding is None:
            raise HTTPException(status_code=404, detail="Schema binding not found")
        db.delete(binding)
        db.commit()
        logger.info("schema_binding_deleted")
        return Response(status_code=204)

    return router
