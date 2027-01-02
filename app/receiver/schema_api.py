"""Schema registry endpoints, and the lookup that ingestion uses."""

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.db.models import AuditLog, EventSchemaActivation, EventSchemaVersion
from app.receiver.errors import ErrorEnvelope
from app.schemas import breaking_changes, check_document, payload_errors

logger = logging.getLogger("relaygrid.api")

SCHEMA_ID_PATTERN = r"^[A-Za-z0-9._:-]{1,255}$"
MAX_VERSION = 2**31 - 1
CompatibilityMode = Literal["BACKWARD", "FORWARD", "FULL", "NONE"]


class SchemaCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_id: str = Field(pattern=SCHEMA_ID_PATTERN)
    document: dict[str, Any]
    compatibility_mode: CompatibilityMode = "BACKWARD"

    @field_validator("document")
    @classmethod
    def supported_document(cls, document: dict[str, Any]) -> dict[str, Any]:
        check_document(document)
        return document


class SchemaResponse(BaseModel):
    schema_id: str
    version: int
    document: dict[str, Any]
    compatibility_mode: CompatibilityMode
    status: Literal["draft", "active", "superseded"]
    created_at: datetime


class SchemaValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payload: dict[str, Any]
    version: int | None = Field(default=None, ge=1, le=MAX_VERSION)


class SchemaValidateResponse(BaseModel):
    schema_id: str
    version: int
    valid: bool


class SchemaPage(BaseModel):
    items: list[SchemaResponse]
    total: int
    limit: int
    offset: int


def _lock(db: Session, schema_id: str) -> None:
    """One writer per schema at a time, until the transaction ends."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text(
                "SELECT pg_advisory_xact_lock("
                "hashtext('relaygrid.schema:' || current_schema() || ':' || :schema_id))"
            ),
            {"schema_id": schema_id},
        )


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
    return [
        SchemaResponse(
            schema_id=record.schema_id,
            version=record.version,
            document=record.document,
            compatibility_mode=record.compatibility_mode,
            status=(
                "active"
                if active.get(record.schema_id) == record.version
                else "superseded"
                if (record.schema_id, record.version) in activated
                else "draft"
            ),
            created_at=record.created_at,
        )
        for record in records
    ]


def _reject(error_type: str, field: str, message: str) -> None:
    raise HTTPException(
        status_code=422,
        detail=[{"type": error_type, "loc": ["body", field], "msg": message}],
    )


def validate_against_schema(
    db: Session,
    schema_id: str,
    version: int | None,
    payload: dict[str, Any],
    *,
    allow_drafts: bool = False,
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
    if not allow_drafts and db.get(EventSchemaActivation, (schema_id, version)) is None:
        _reject(
            "schema_version_inactive",
            "schema_version",
            "Schema version has never been activated",
        )
    if errors := payload_errors(record.document, payload):
        raise HTTPException(status_code=422, detail=errors)
    return version


def create_schema_router(
    auth_dependency,
    audit_log_factory: Callable[[str, str, int], AuditLog],
) -> APIRouter:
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
        current = _latest_activation(db, body.schema_id)
        if current is not None:
            active = db.get(EventSchemaVersion, (body.schema_id, current.version))
            if active is None:
                raise HTTPException(
                    status_code=500, detail="Active schema version unavailable"
                )
            problems = []
            if body.compatibility_mode in ("BACKWARD", "FULL"):
                problems.extend(breaking_changes(active.document, body.document))
            if body.compatibility_mode in ("FORWARD", "FULL"):
                problems.extend(breaking_changes(body.document, active.document))
            if problems:
                problems = list(dict.fromkeys(problems))
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Not {body.compatibility_mode.lower()} compatible with "
                        f"active version {active.version}: "
                        + "; ".join(problems[:10])
                    ),
                )
        record = EventSchemaVersion(
            schema_id=body.schema_id,
            version=latest.version + 1 if latest else 1,
            document=body.document,
            compatibility_mode=body.compatibility_mode,
        )
        db.add(record)
        db.add(
            audit_log_factory(
                "schema.version_created", record.schema_id, record.version
            )
        )
        try:
            db.commit()
        except SQLAlchemyError:
            db.rollback()
            logger.exception(
                "schema_version_persist_failed",
                extra={
                    "fields": {
                        "schema_id": record.schema_id,
                        "version": record.version,
                    }
                },
            )
            raise HTTPException(
                status_code=500, detail="Failed to persist schema version"
            ) from None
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
        "/{schema_id}/validate",
        response_model=SchemaValidateResponse,
        responses={422: {"model": ErrorEnvelope}},
    )
    def validate_schema_payload(
        schema_id: Annotated[str, Path(pattern=SCHEMA_ID_PATTERN)],
        body: SchemaValidateRequest,
        db: Session = Depends(get_db),
    ):
        version = validate_against_schema(
            db, schema_id, body.version, body.payload, allow_drafts=True
        )
        return SchemaValidateResponse(schema_id=schema_id, version=version, valid=True)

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
            db.add(
                audit_log_factory(
                    "schema.version_activated", schema_id, version
                )
            )
            try:
                db.commit()
            except SQLAlchemyError:
                db.rollback()
                logger.exception(
                    "schema_version_activation_failed",
                    extra={"fields": {"schema_id": schema_id, "version": version}},
                )
                raise HTTPException(
                    status_code=500, detail="Failed to activate schema version"
                ) from None
            logger.info(
                "schema_version_activated",
                extra={"fields": {"schema_id": schema_id, "version": version}},
            )
        return _responses(db, [record])[0]

    return router
