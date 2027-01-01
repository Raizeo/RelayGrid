"""Best-effort, process-local alerts for committed terminal failures."""

import threading
import time
from concurrent.futures import Future, TimeoutError
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import httpx

from app.delivery.errors import DeliveryErrorCode
from app.delivery.network_policy import NetworkPolicy, SSRFProtectedTransport
from app.metrics import FAILURE_ALERTS_TOTAL, metrics_enabled

ALERT_TIMEOUT_SECONDS = 3.0


@dataclass(frozen=True)
class FailureAlert:
    event_id: UUID
    event_type: str
    attempts: int
    error_code: DeliveryErrorCode
    occurred_at: datetime

    def payload(self, suppressed_count: int) -> dict[str, str | int]:
        return {
            "event_id": str(self.event_id),
            "event_type": self.event_type.partition("?")[0],
            "attempts": self.attempts,
            "error_code": self.error_code.value,
            "occurred_at": self.occurred_at.isoformat(),
            "suppressed_count": suppressed_count,
        }


@dataclass
class _Bucket:
    next_at: float = 0.0
    first: FailureAlert | None = None
    latest_suppressed: FailureAlert | None = None
    suppressed_count: int = 0


def _count(outcome: str) -> None:
    if metrics_enabled():
        FAILURE_ALERTS_TOTAL.labels(outcome=outcome).inc()


class FailureAlerts:
    def __init__(self, url: str, cooldown: float, policy: NetworkPolicy) -> None:
        self._url = url
        self._cooldown = cooldown
        self._policy = policy
        self._changed = threading.Condition()
        # A fixed number of slots, regardless of event count or destination latency.
        self._buckets = {code: _Bucket() for code in DeliveryErrorCode}
        self._closed = False
        self._in_flight: Future[bool] | None = None
        threading.Thread(target=self._run, name="relaygrid-failure-alerts", daemon=True).start()

    def submit(self, alert: FailureAlert) -> None:
        with self._changed:
            if self._closed:
                return
            bucket = self._buckets[alert.error_code]
            suppressed = (
                bucket.first is not None
                or bucket.latest_suppressed is not None
                or time.monotonic() < bucket.next_at
            )
            if suppressed:
                bucket.latest_suppressed = alert
                bucket.suppressed_count += 1
            else:
                bucket.first = alert
            self._changed.notify()

        if suppressed:
            _count("suppressed")

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify()

    def _take(self) -> tuple[FailureAlert, int] | None:
        with self._changed:
            while not self._closed:
                now = time.monotonic()
                bucket = min(
                    (entry for entry in self._buckets.values()
                     if entry.first is not None or entry.latest_suppressed is not None),
                    key=lambda entry: entry.next_at,
                    default=None,
                )
                if bucket is None:
                    self._changed.wait()
                    continue
                if bucket.next_at > now:
                    self._changed.wait(bucket.next_at - now)
                    continue

                bucket.next_at = now + self._cooldown
                if bucket.first is not None:
                    alert, bucket.first = bucket.first, None
                    return alert, 0
                alert, bucket.latest_suppressed = bucket.latest_suppressed, None
                count, bucket.suppressed_count = bucket.suppressed_count, 0
                assert alert is not None
                return alert, count
        return None

    def _run(self) -> None:
        while (item := self._take()) is not None:
            _count("sent" if self._send_with_deadline(*item) else "error")

    def _send_with_deadline(self, alert: FailureAlert, count: int) -> bool:
        # Blocking DNS can outlive socket timeouts. Limit both the time we wait
        # and the number of calls that can still be running after a deadline.
        if self._in_flight is not None and not self._in_flight.done():
            return False
        result: Future[bool] = Future()
        self._in_flight = result

        def send() -> None:
            try:
                result.set_result(self._send(alert, count))
            except Exception:
                result.set_result(False)

        threading.Thread(target=send, name="relaygrid-alert-http", daemon=True).start()
        try:
            return result.result(timeout=ALERT_TIMEOUT_SECONDS)
        except TimeoutError:
            return False

    def _send(self, alert: FailureAlert, count: int) -> bool:
        # Use the protected transport directly so HTTPX's client logs cannot
        # record the configured URL, which may contain a secret query string.
        request = httpx.Request(
            "POST",
            self._url,
            json=alert.payload(count),
            extensions={"timeout": httpx.Timeout(ALERT_TIMEOUT_SECONDS).as_dict()},
        )
        with SSRFProtectedTransport(policy=self._policy) as transport:
            response = transport.handle_request(request)
            try:
                return 200 <= response.status_code < 300
            finally:
                response.close()
