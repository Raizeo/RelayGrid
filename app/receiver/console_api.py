"""Read-only operational API endpoints powering the RelayGrid console."""

from __future__ import annotations

import base64
import json
import math
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import case, func, select
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app import telemetry
from app.delivery.errors import DeliveryErrorCode
from app.db.database import get_db
from app.db.models import DeliveryAttempt, Event
from app.metrics import metrics_enabled
from app.receiver.errors import ErrorEnvelope
from app.receiver.params import normalize_utc_timestamp
from app.settings import get_settings

RangeKey = Literal["24h", "7d", "30d"]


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

    @router.get(
        "/attempts",
        response_model=ConsoleAttemptPage,
        responses={422: {"model": ErrorEnvelope}},
    )
    def list_all_attempts(
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        status: Literal["processing", "delivered", "retry_scheduled", "failed", "interrupted"] | None = None,
        event_id: UUID | None = None,
        event_type: str | None = Query(default=None, min_length=1, max_length=255),
        error_code: DeliveryErrorCode | None = None,
        started_after: datetime | None = None,
        started_before: datetime | None = None,
        cursor: str | None = Query(default=None),
        db: Session = Depends(get_db),
        _: None = Depends(auth_dependency),
    ):
        started_after = normalize_utc_timestamp(started_after, "started_after")
        started_before = normalize_utc_timestamp(started_before, "started_before")
        if started_after is not None and started_before is not None and started_after > started_before:
            raise HTTPException(
                status_code=422,
                detail=[
                    {
                        "type": "value_error",
                        "loc": ["query"],
                        "msg": "started_after must not be later than started_before",
                    }
                ],
            )

        current_filters = {
            "status": status,
            "event_id": str(event_id) if event_id is not None else None,
            "event_type": event_type,
            "error_code": error_code.value if error_code is not None else None,
            "started_after": started_after.isoformat() if started_after is not None else None,
            "started_before": started_before.isoformat() if started_before is not None else None,
        }

        def _decode(tok):
            try:
                padded = tok + "=" * (-len(tok) % 4)
                raw = base64.urlsafe_b64decode(padded.encode())
                val = json.loads(raw)
            except Exception as exc:
                raise HTTPException(
                    status_code=422,
                    detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}],
                ) from exc
            if not isinstance(val, dict) or val.get("v") != 1:
                raise HTTPException(
                    status_code=422,
                    detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}],
                )
            cursor_filters = val.get("filters")
            if not isinstance(cursor_filters, dict) or cursor_filters != current_filters:
                raise HTTPException(
                    status_code=422,
                    detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Cursor does not match filters"}],
                )
            return val

        cursor_payload = _decode(cursor) if cursor is not None else None

        query = select(DeliveryAttempt, Event.event_type, Event.status, Event.request_id).join(
            Event, DeliveryAttempt.event_id == Event.id
        )
        count_query = select(func.count()).select_from(DeliveryAttempt)
        if status:
            query = query.where(DeliveryAttempt.status == status)
            count_query = count_query.where(DeliveryAttempt.status == status)
        if event_id is not None:
            query = query.where(DeliveryAttempt.event_id == event_id)
            count_query = count_query.where(DeliveryAttempt.event_id == event_id)
        if event_type is not None:
            query = query.where(Event.event_type == event_type)
            count_query = count_query.join(Event, DeliveryAttempt.event_id == Event.id).where(
                Event.event_type == event_type
            )
        if error_code is not None:
            query = query.where(DeliveryAttempt.error_code == error_code.value)
            count_query = count_query.where(DeliveryAttempt.error_code == error_code.value)
        if started_after is not None:
            query = query.where(DeliveryAttempt.started_at >= started_after)
            count_query = count_query.where(DeliveryAttempt.started_at >= started_after)
        if started_before is not None:
            query = query.where(DeliveryAttempt.started_at <= started_before)
            count_query = count_query.where(DeliveryAttempt.started_at <= started_before)

        if cursor_payload is not None:
            last = cursor_payload.get("last")
            if not isinstance(last, dict):
                raise HTTPException(
                    status_code=422,
                    detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}],
                )
            try:
                last_started = datetime.fromisoformat(last["started_at"])
                last_attempt_number = int(last["attempt_number"])
                last_id = UUID(last["id"])
            except (KeyError, ValueError, TypeError) as exc:
                raise HTTPException(
                    status_code=422,
                    detail=[{"type": "value_error", "loc": ["query", "cursor"], "msg": "Invalid cursor"}],
                ) from exc
            query = query.where(
                or_(
                    DeliveryAttempt.started_at < last_started,
                    and_(DeliveryAttempt.started_at == last_started, DeliveryAttempt.attempt_number < last_attempt_number),
                    and_(
                        DeliveryAttempt.started_at == last_started,
                        DeliveryAttempt.attempt_number == last_attempt_number,
                        DeliveryAttempt.id < last_id,
                    ),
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
                        "filters": current_filters,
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
        now = datetime.now(timezone.utc)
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

        event_window = and_(
            Event.created_at >= window_start, Event.created_at < window_end
        )
        attempt_window = and_(
            DeliveryAttempt.started_at >= window_start,
            DeliveryAttempt.started_at < window_end,
        )
        # Compare exact UTC boundaries on both databases. In particular, SQLite's
        # date functions can round the last microseconds into the next hour.
        bucket = case(
            *(
                (Event.created_at < window_start + step * i, i - 1)
                for i in range(1, bucket_count)
            ),
            else_=bucket_count - 1,
        ).label("bucket")
        event_counts = [
            func.count().filter(Event.status == status).label(status)
            for status in AnalyticsTotals.model_fields
            if status != "received"
        ]
        buckets = {
            row["bucket"]: row
            for row in db.execute(
                select(bucket, func.count().label("received"), *event_counts)
                .where(event_window)
                .group_by(bucket)
            ).mappings()
        }
        totals = AnalyticsTotals(
            **{
                field: sum(row[field] for row in buckets.values())
                for field in AnalyticsTotals.model_fields
            }
        )
        series = [
            AnalyticsSeriesPoint(
                label=(window_start + step * i).strftime(fmt),
                received=buckets[i]["received"] if i in buckets else 0,
                delivered=buckets[i]["delivered"] if i in buckets else 0,
                failed=buckets[i]["failed"] if i in buckets else 0,
            )
            for i in range(bucket_count)
        ]
        terminal = totals.delivered + totals.failed
        delivery_rate = (
            round(totals.delivered / terminal * 100, 1) if terminal else None
        )

        count = func.count()
        top_event_types = [
            EventTypeBreakdown(
                event_type=name,
                count=total,
                delivered=delivered,
                failed=failed,
                share=round(total / totals.received * 100, 1)
                if totals.received
                else 0.0,
            )
            for name, total, delivered, failed in db.execute(
                select(
                    Event.event_type,
                    count,
                    count.filter(Event.status == "delivered"),
                    count.filter(Event.status == "failed"),
                )
                .where(event_window)
                .group_by(Event.event_type)
                .order_by(count.desc(), Event.event_type)
                .limit(8)
            )
        ]
        recent_failures = [
            RecentFailureItem(**row)
            for row in db.execute(
                select(
                    Event.id,
                    Event.event_type,
                    Event.attempts,
                    Event.last_error,
                    Event.created_at,
                )
                .where(event_window, Event.status == "failed")
                .order_by(Event.created_at.desc(), Event.id.desc())
                .limit(5)
            ).mappings()
        ]

        duration = DeliveryAttempt.duration_ms
        ms = case((duration < 0, 0), else_=duration)
        stats = (
            db.execute(
                select(
                    count.label("total"),
                    *(
                        count.filter(DeliveryAttempt.status == status).label(status)
                        for status in AnalyticsAttemptCounts.model_fields
                    ),
                    func.count(duration).label("samples"),
                    func.sum(ms).label("elapsed"),
                    count.filter(ms < 100).label("fast"),
                    count.filter(ms.between(100, 499)).label("medium"),
                    count.filter(ms.between(500, 1999)).label("slow"),
                    count.filter(ms >= 2000).label("long"),
                ).where(attempt_window)
            )
            .mappings()
            .one()
        )
        attempt_counts = AnalyticsAttemptCounts(
            **{status: stats[status] for status in AnalyticsAttemptCounts.model_fields}
        )
        retries = attempt_counts.retry_scheduled + attempt_counts.interrupted
        retry_rate = (
            round(retries / stats["total"] * 100, 1) if stats["total"] else None
        )
        duration_total = stats["samples"]
        latency_buckets = [stats[key] for key in ("fast", "medium", "slow", "long")]
        avg_latency = p95_latency = None
        if duration_total:
            avg_latency = round(stats["elapsed"] / duration_total, 1)
            # Same nearest rank as before, fetching only the selected duration.
            p95_latency = db.scalar(
                select(ms)
                .where(attempt_window, duration.is_not(None))
                .order_by(duration)
                .offset(math.ceil(0.95 * duration_total) - 1)
                .limit(1)
            )

        bucket_labels = ("< 100 ms", "100–500 ms", "500 ms–2 s", "> 2 s")
        latency_distribution = [
            LatencyBucket(
                label=label,
                count=count,
                percentage=round((count / duration_total) * 100, 1) if duration_total > 0 else 0.0,
            )
            for label, count in zip(bucket_labels, latency_buckets, strict=True)
        ]

        return AnalyticsSummary(
            range=range_key,
            window_start=window_start,
            window_end=window_end,
            totals=totals,
            attempt_counts=attempt_counts,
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
