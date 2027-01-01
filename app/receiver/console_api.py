"""Read-only operational API endpoints powering the RelayGrid console."""

from __future__ import annotations

import base64
import json
import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import case, func, select, text
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app import telemetry
from app.delivery.errors import DeliveryErrorCode
from app.db.database import get_db
from app.db.models import DeliveryAttempt, Event
from app.metrics import metrics_enabled
from app.receiver.errors import ErrorEnvelope
from app.settings import get_settings

RangeKey = Literal["24h", "7d", "30d"]


def _aware_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _bucket_start(column, range_key: RangeKey, dialect: str):
    """SQL expression for the start of the UTC hour or day that holds `column`."""
    if dialect == "postgresql":
        # timezone('UTC', ...) keeps the session time zone out of date_trunc.
        unit = "hour" if range_key == "24h" else "day"
        return func.date_trunc(unit, func.timezone("UTC", column))
    # SQLite (tests) stores these timestamps as UTC without an offset.
    pattern = "%Y-%m-%d %H:00:00" if range_key == "24h" else "%Y-%m-%d 00:00:00"
    return func.strftime(pattern, column)


def _p95_duration(db: Session, duration, in_window, total: int) -> float:
    """percentile_cont(0.95), or the same interpolation on SQLite."""
    if db.get_bind().dialect.name == "postgresql":
        query = select(func.percentile_cont(0.95).within_group(duration))
        return db.scalar(query.where(*in_window))
    # SQLite has no percentile_cont: read only the two values around the rank.
    rank = 0.95 * (total - 1)
    lower = math.floor(rank)
    values = db.scalars(
        select(duration)
        .where(*in_window, DeliveryAttempt.duration_ms.is_not(None))
        .order_by(duration)
        .offset(lower)
        .limit(2)
    ).all()
    return values[0] + (values[-1] - values[0]) * (rank - lower)


def sanitize_target_origin(url: str) -> str:
    """Return scheme://host[:port] with userinfo, path, query, and fragment stripped."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return "unconfigured"
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{host}{port}"
    except ValueError:
        return "unconfigured"


class ConsoleAttemptItem(BaseModel):
    id: UUID
    event_id: UUID
    event_type: str
    event_status: str
    request_id: str | None
    attempt_number: int
    status: str
    started_at: datetime
    completed_at: datetime | None
    response_status: int | None
    error: str | None
    error_code: DeliveryErrorCode | None
    duration_ms: int | None
    next_retry_at: datetime | None


class ConsoleAttemptPage(BaseModel):
    items: list[ConsoleAttemptItem]
    total: int
    limit: int
    offset: int
    has_more: bool = False
    next_cursor: str | None = None


class AnalyticsTotals(BaseModel):
    received: int
    delivered: int
    pending: int
    processing: int
    retry_scheduled: int
    failed: int


class AnalyticsAttemptCounts(BaseModel):
    delivered: int
    retry_scheduled: int
    failed: int
    interrupted: int
    processing: int


class AnalyticsSeriesPoint(BaseModel):
    label: str
    received: int
    delivered: int
    failed: int


class LatencyBucket(BaseModel):
    label: str
    count: int
    percentage: float


class EventTypeBreakdown(BaseModel):
    event_type: str
    count: int
    delivered: int
    failed: int
    share: float


class RecentFailureItem(BaseModel):
    id: UUID
    event_type: str
    attempts: int
    last_error: str | None
    created_at: datetime


class AnalyticsSummary(BaseModel):
    range: RangeKey
    window_start: datetime
    window_end: datetime
    totals: AnalyticsTotals
    attempt_counts: AnalyticsAttemptCounts
    delivery_rate: float | None
    retry_rate: float | None
    avg_latency_ms: float | None
    p95_latency_ms: float | None
    series: list[AnalyticsSeriesPoint]
    latency_distribution: list[LatencyBucket]
    top_event_types: list[EventTypeBreakdown]
    recent_failures: list[RecentFailureItem]


class SystemInfo(BaseModel):
    version: str
    auth_enabled: bool
    delivery_target_origin: str
    max_delivery_attempts: int
    delivery_timeout_seconds: float
    processing_lease_seconds: float
    worker_concurrency: int
    worker_batch_size: int
    retry_backoff_base_seconds: float
    retry_backoff_max_seconds: float
    max_event_payload_bytes: int
    metrics_enabled: bool
    tracing_enabled: bool
    test_webhook_enabled: bool


def create_console_router(*, auth_dependency, test_webhook_flag) -> APIRouter:
    router = APIRouter(
        prefix="/v1",
        tags=["console"],
        responses={401: {"model": ErrorEnvelope}},
    )

    @router.get("/attempts", response_model=ConsoleAttemptPage)
    def list_all_attempts(
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        status: Literal["processing", "delivered", "retry_scheduled", "failed", "interrupted"] | None = None,
        cursor: str | None = Query(default=None),
        db: Session = Depends(get_db),
        _: None = Depends(auth_dependency),
    ):
        def _decode(tok):
            try:
                padded = tok + "=" * (-len(tok) % 4)
                raw = base64.urlsafe_b64decode(padded.encode())
                val = json.loads(raw)
            except Exception as exc:
                raise HTTPException(status_code=422, detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}]) from exc
            if not isinstance(val, dict) or val.get("v") != 1:
                raise HTTPException(status_code=422, detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}])
            if val.get("status") != status:
                raise HTTPException(status_code=422, detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Cursor does not match filters"}])
            return val

        cursor_payload = _decode(cursor) if cursor is not None else None

        query = select(DeliveryAttempt, Event.event_type, Event.status, Event.request_id).join(
            Event, DeliveryAttempt.event_id == Event.id
        )
        count_query = select(func.count()).select_from(DeliveryAttempt)
        if status:
            query = query.where(DeliveryAttempt.status == status)
            count_query = count_query.where(DeliveryAttempt.status == status)

        if cursor_payload is not None:
            last = cursor_payload.get("last")
            if not isinstance(last, dict):
                raise HTTPException(status_code=422, detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}])
            try:
                last_started = datetime.fromisoformat(last["started_at"])
                last_attempt_number = int(last["attempt_number"])
                last_id = UUID(last["id"])
            except (KeyError, ValueError, TypeError) as exc:
                raise HTTPException(status_code=422, detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}]) from exc
            query = query.where(
                or_(
                    DeliveryAttempt.started_at < last_started,
                    and_(DeliveryAttempt.started_at == last_started, DeliveryAttempt.attempt_number < last_attempt_number),
                    and_(DeliveryAttempt.started_at == last_started, DeliveryAttempt.attempt_number == last_attempt_number, DeliveryAttempt.id < last_id),
                )
            )

        fetch_limit = limit + 1
        fetch_offset = 0 if cursor_payload is not None else offset
        rows = db.execute(
            query.order_by(DeliveryAttempt.started_at.desc(), DeliveryAttempt.attempt_number.desc(), DeliveryAttempt.id.desc())
            .limit(fetch_limit)
            .offset(fetch_offset)
        ).all()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        total = db.scalar(count_query) or 0

        next_cursor = None
        if has_more and page_rows:
            last_attempt, _, _, _ = page_rows[-1]
            next_cursor = base64.urlsafe_b64encode(
                json.dumps(
                    {
                        "v": 1,
                        "status": status,
                        "last": {
                            "started_at": last_attempt.started_at.isoformat(),
                            "attempt_number": last_attempt.attempt_number,
                            "id": str(last_attempt.id),
                        },
                    },
                    sort_keys=True,
                    default=str,
                ).encode()
            ).decode().rstrip("=")

        return ConsoleAttemptPage(
            items=[
                ConsoleAttemptItem(
                    id=attempt.id,
                    event_id=attempt.event_id,
                    event_type=event_type,
                    event_status=event_status,
                    request_id=request_id,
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
                for attempt, event_type, event_status, request_id in page_rows
            ],
            total=total,
            limit=limit,
            offset=offset,
            has_more=has_more,
            next_cursor=next_cursor,
        )

    @router.get("/analytics/summary", response_model=AnalyticsSummary)
    def analytics_summary(
        range_key: RangeKey = Query(default="24h", alias="range"),
        db: Session = Depends(get_db),
        _: None = Depends(auth_dependency),
    ):
        now = _utcnow()
        if range_key == "24h":
            bucket_count = 24
            step = timedelta(hours=1)
            window_end = now.replace(minute=0, second=0, microsecond=0) + step
            window_start = window_end - step * bucket_count
            fmt = "%H:%M"
        elif range_key == "7d":
            bucket_count = 7
            step = timedelta(days=1)
            window_end = now.replace(hour=0, minute=0, second=0, microsecond=0) + step
            window_start = window_end - step * bucket_count
            fmt = "%b %d"
        else:
            bucket_count = 30
            step = timedelta(days=1)
            window_end = now.replace(hour=0, minute=0, second=0, microsecond=0) + step
            window_start = window_end - step * bucket_count
            fmt = "%b %d"

        dialect = db.get_bind().dialect.name
        if dialect == "postgresql":
            # One snapshot, so that all the queries below agree.
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        in_window = (Event.created_at >= window_start, Event.created_at < window_end)

        status_counts: Counter[str] = Counter()
        buckets: dict[int, Counter[str]] = defaultdict(Counter)
        bucket = _bucket_start(Event.created_at, range_key, dialect).label("bucket")
        for started, status, count in db.execute(
            select(bucket, Event.status, func.count())
            .where(*in_window)
            .group_by(bucket, Event.status)
        ):
            if isinstance(started, str):
                started = datetime.fromisoformat(started)
            index = (_aware_utc(started) - window_start) // step
            status_counts[status] += count
            buckets[index]["received"] += count
            buckets[index][status] += count

        attempts_in_window = (
            DeliveryAttempt.started_at >= window_start,
            DeliveryAttempt.started_at < window_end,
        )
        attempt_counts: Counter[str] = Counter(
            dict(
                db.execute(
                    select(DeliveryAttempt.status, func.count())
                    .where(*attempts_in_window)
                    .group_by(DeliveryAttempt.status)
                ).all()
            )
        )

        # Negative durations count as zero. NULL stays NULL and is ignored.
        duration = case(
            (DeliveryAttempt.duration_ms < 0, 0), else_=DeliveryAttempt.duration_ms
        )
        duration_total, average, *latency_buckets = db.execute(
            select(
                func.count(duration),
                func.avg(duration),
                func.count().filter(duration < 100),
                func.count().filter(duration >= 100, duration < 500),
                func.count().filter(duration >= 500, duration < 2000),
                func.count().filter(duration >= 2000),
            ).where(*attempts_in_window)
        ).one()

        terminal_events = status_counts["delivered"] + status_counts["failed"]
        delivery_rate = (
            round((status_counts["delivered"] / terminal_events) * 100, 1) if terminal_events > 0 else None
        )
        total_attempts = attempt_counts.total()
        retried_attempts = attempt_counts["retry_scheduled"] + attempt_counts["interrupted"]
        retry_rate = round((retried_attempts / total_attempts) * 100, 1) if total_attempts > 0 else None

        avg_latency: float | None = None
        p95_latency: float | None = None
        if duration_total:
            avg_latency = round(float(average), 1)
            p95 = _p95_duration(db, duration, attempts_in_window, duration_total)
            p95_latency = round(float(p95), 1)

        series = [
            AnalyticsSeriesPoint(
                label=(window_start + step * i).strftime(fmt),
                received=buckets[i]["received"],
                delivered=buckets[i]["delivered"],
                failed=buckets[i]["failed"],
            )
            for i in range(bucket_count)
        ]

        bucket_labels = ("< 100 ms", "100–500 ms", "500 ms–2 s", "> 2 s")
        latency_distribution = [
            LatencyBucket(
                label=label,
                count=count,
                percentage=round((count / duration_total) * 100, 1) if duration_total > 0 else 0.0,
            )
            for label, count in zip(bucket_labels, latency_buckets, strict=True)
        ]

        total_received = status_counts.total()
        type_count = func.count().label("total")
        top_event_types = [
            EventTypeBreakdown(
                event_type=row.event_type,
                count=row.total,
                delivered=row.delivered,
                failed=row.failed,
                share=round((row.total / total_received) * 100, 1),
            )
            for row in db.execute(
                select(
                    Event.event_type,
                    type_count,
                    func.count().filter(Event.status == "delivered").label("delivered"),
                    func.count().filter(Event.status == "failed").label("failed"),
                )
                .where(*in_window)
                .group_by(Event.event_type)
                .order_by(type_count.desc(), Event.event_type)
                .limit(8)
            )
        ]

        recent_failures = [
            RecentFailureItem(**row._mapping)
            for row in db.execute(
                select(
                    Event.id,
                    Event.event_type,
                    Event.attempts,
                    Event.last_error,
                    Event.created_at,
                )
                .where(*in_window, Event.status == "failed")
                .order_by(Event.created_at.desc())
                .limit(5)
            )
        ]

        return AnalyticsSummary(
            range=range_key,
            window_start=window_start,
            window_end=window_end,
            totals=AnalyticsTotals(
                received=total_received,
                delivered=status_counts["delivered"],
                pending=status_counts["pending"],
                processing=status_counts["processing"],
                retry_scheduled=status_counts["retry_scheduled"],
                failed=status_counts["failed"],
            ),
            attempt_counts=AnalyticsAttemptCounts(
                delivered=attempt_counts["delivered"],
                retry_scheduled=attempt_counts["retry_scheduled"],
                failed=attempt_counts["failed"],
                interrupted=attempt_counts["interrupted"],
                processing=attempt_counts["processing"],
            ),
            delivery_rate=delivery_rate,
            retry_rate=retry_rate,
            avg_latency_ms=avg_latency,
            p95_latency_ms=p95_latency,
            series=series,
            latency_distribution=latency_distribution,
            top_event_types=top_event_types,
            recent_failures=recent_failures,
        )

    @router.get("/system/info", response_model=SystemInfo)
    def system_info(_: None = Depends(auth_dependency)):
        settings = get_settings()
        return SystemInfo(
            version="0.2.0",
            auth_enabled=bool(settings.api.api_key),
            delivery_target_origin=sanitize_target_origin(settings.worker.delivery_url),
            max_delivery_attempts=settings.worker.max_delivery_attempts,
            delivery_timeout_seconds=settings.worker.delivery_timeout_seconds,
            processing_lease_seconds=settings.worker.processing_lease_seconds,
            worker_concurrency=settings.worker.concurrency,
            worker_batch_size=settings.worker.batch_size,
            retry_backoff_base_seconds=settings.worker.retry_backoff_base_seconds,
            retry_backoff_max_seconds=settings.worker.retry_backoff_max_seconds,
            max_event_payload_bytes=settings.api.max_event_payload_bytes,
            metrics_enabled=metrics_enabled(),
            tracing_enabled=telemetry.enabled(),
            test_webhook_enabled=test_webhook_flag(),
        )

    return router
