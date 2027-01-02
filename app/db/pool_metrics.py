"""Low-cardinality Prometheus instrumentation for SQLAlchemy QueuePool."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from sqlalchemy import event
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.pool import QueuePool

from app.metrics import (
    DB_POOL_CHECKOUT_TIMEOUTS_TOTAL,
    DB_POOL_CHECKOUT_WAIT_SECONDS,
    DB_POOL_CONNECTIONS,
)

POOL_SERVICES = frozenset({"api", "worker"})


class InstrumentedQueuePool(QueuePool):
    """QueuePool that records acquisition wait and timeout outcomes."""

    def __init__(self, *args: Any, metrics_service: str = "api", **kwargs: Any) -> None:
        if metrics_service not in POOL_SERVICES:
            raise ValueError("Database pool metrics service must be api or worker")
        self._metrics_service = metrics_service
        super().__init__(*args, **kwargs)
        self._refresh_connection_gauges()
        event.listen(self, "checkout", self._on_checkout)

    def _do_return_conn(self, record: Any) -> None:
        try:
            super()._do_return_conn(record)
        finally:
            self._refresh_connection_gauges()

    def _do_get(self):
        started = time.perf_counter()
        try:
            return super()._do_get()
        except SQLAlchemyTimeoutError:
            DB_POOL_CHECKOUT_TIMEOUTS_TOTAL.labels(service=self._metrics_service).inc()
            raise
        finally:
            DB_POOL_CHECKOUT_WAIT_SECONDS.labels(service=self._metrics_service).observe(
                max(0.0, time.perf_counter() - started)
            )

    def _refresh_connection_gauges(self) -> None:
        labels = {"service": self._metrics_service}
        DB_POOL_CONNECTIONS.labels(**labels, state="checked_out").set(self.checkedout())
        DB_POOL_CONNECTIONS.labels(**labels, state="overflow").set(max(0, self.overflow()))

    def _on_checkout(self, *_args: Any) -> None:
        self._refresh_connection_gauges()

def instrumented_pool_class(service: str) -> type[InstrumentedQueuePool]:
    """Return an engine-ready QueuePool class bound to the API or worker label."""

    if service not in POOL_SERVICES:
        raise ValueError("Database pool metrics service must be api or worker")

    class ServiceQueuePool(InstrumentedQueuePool):
        def __init__(self, creator: Callable[[], Any], **kwargs: Any) -> None:
            super().__init__(creator, metrics_service=service, **kwargs)

    ServiceQueuePool.__name__ = f"{service.title()}InstrumentedQueuePool"
    return ServiceQueuePool
