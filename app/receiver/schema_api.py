"""Schema registry endpoints, and the lookup that ingestion uses."""

import logging
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, exists, func, select, text
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.db.models import EventSchemaActivation, EventSchemaVersion
from app.receiver.errors import ErrorEnvelope
from app.schemas import breaking_changes, check_document, payload_errors

logger = logging.getLogger("relaygrid.api")

SCHEMA_ID_PATTERN = r"^[A-Za-z0-9._:-]{1,255}$"
MAX_VERSION = 2**31 - 1


class SchemaCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_id: str = Field(pattern=SCHEMA_ID_PATTERN)
    document: dict[str, Any]

    @field_validator("document")
    @classmethod
    def supported_document(cls, document: dict[str, Any]) -> dict[str, Any]:
        check_document(document)
        return document


SchemaStatus = Literal["draft", "active", "superseded"]


class SchemaResponse(BaseModel):
    schema_id: str
    version: int
    document: dict[str, Any]
    status: SchemaStatus
    created_at: datetime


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


def _status_filter(status: SchemaStatus):
    if status == "draft":
        return ~exists(
            select(EventSchemaActivation.version).where(
                EventSchemaActivation.schema_id == EventSchemaVersion.schema_id,
                EventSchemaActivation.version == EventSchemaVersion.version,
            )
        )
    latest_sequence = (
        select(
            EventSchemaActivation.schema_id.label("schema_id"),
            func.max(EventSchemaActivation.sequence).label("max_sequence"),
        )
        .group_by(EventSchemaActivation.schema_id)
        .subquery()
    )
    sequence_match = (
        EventSchemaActivation.sequence == latest_sequence.c.max_sequence
        if status == "active"
        else EventSchemaActivation.sequence < latest_sequence.c.max_sequence
    )
    return exists(
        select(EventSchemaActivation.version)
        .select_from(EventSchemaActivation)
        .join(
            latest_sequence,
            and_(
                EventSchemaActivation.schema_id == latest_sequence.c.schema_id,
                sequence_match,
            ),
        )
        .where(
            EventSchemaActivation.schema_id == EventSchemaVersion.schema_id,
            EventSchemaActivation.version == EventSchemaVersion.version,
        )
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
        status: SchemaStatus | None = Query(default=None),
    ):
        query = select(EventSchemaVersion)
        count = select(func.count()).select_from(EventSchemaVersion)
        if schema_id is not None:
            query = query.where(EventSchemaVersion.schema_id == schema_id)
            count = count.where(EventSchemaVersion.schema_id == schema_id)
        if status is not None:
            predicate = _status_filter(status)
            query = query.where(predicate)
            count = count.where(predicate)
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

    @router.get(
        "/{schema_id}",
        response_model=SchemaResponse,
        responses={404: {"model": ErrorEnvelope}, 422: {"model": ErrorEnvelope}},
    )
    def get_active_schema(
        schema_id: Annotated[str, Path(pattern=SCHEMA_ID_PATTERN)],
        db: Session = Depends(get_db),
    ):
        current = _latest_activation(db, schema_id)
        if current is None:
            raise HTTPException(status_code=404, detail="Active schema version not found")
        record = db.get(EventSchemaVersion, (schema_id, current.version))
        if record is None:
            raise HTTPException(status_code=404, detail="Active schema version not found")
        return _responses(db, [record])[0]

    @router.get(
        "/{schema_id}/versions/{version}",
        response_model=SchemaResponse,
        responses={404: {"model": ErrorEnvelope}, 422: {"model": ErrorEnvelope}},
    )
    def get_schema_version(
        schema_id: Annotated[str, Path(pattern=SCHEMA_ID_PATTERN)],
        version: Annotated[int, Path(ge=1, le=MAX_VERSION)],
        db: Session = Depends(get_db),
    ):
        record = db.get(EventSchemaVersion, (schema_id, version))
        if record is None:
            raise HTTPException(status_code=404, detail="Schema version not found")
        return _responses(db, [record])[0]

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

    return router
