"""Elects the one worker that does cluster-wide maintenance.

The leader owns a row in ``worker_leases`` until ``expires_at`` and keeps moving
that time forward. When it stops, another worker takes the row over.

Why not a session advisory lock? PostgreSQL would release it as soon as the
connection ends, so a crash is noticed earlier. But every worker would need a
connection of its own for as long as it runs, and behind PgBouncer's transaction
pooling the lock would belong to whichever client gets that connection next. A
lease only needs short transactions. Its price is that after a crash nobody leads
until the lease runs out.

Two workers can overlap for a moment if one pass of maintenance takes longer than
the lease. So maintenance must be safe to run twice, as the cleanup is with its
row locks. Work that is not can store ``fencing_token`` and refuse a lower one.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from opentelemetry.instrumentation.utils import suppress_instrumentation
from sqlalchemy import case, func, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app.db.models import WorkerLease
from app.metrics import WORKER_IS_LEADER

logger = logging.getLogger("relaygrid.worker")

MAINTENANCE = "maintenance"


@dataclass(frozen=True)
class LeaderStatus:
    is_leader: bool
    fencing_token: int | None = None
    expires_at: datetime | None = None


STANDBY = LeaderStatus(is_leader=False)


def _utc(value: datetime) -> datetime:
    # SQLite returns times without a zone. They are all stored in UTC.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class MaintenanceLeader:
    def __init__(
        self,
        lease_seconds: float,
        *,
        owner_id: UUID | None = None,
        name: str = MAINTENANCE,
        on_loss: Callable[[], None] | None = None,
    ) -> None:
        self.lease_seconds = lease_seconds
        self.owner_id = owner_id or uuid4()
        self.name = name
        self._on_loss = on_loss
        self._status = STANDBY
        # On this process's own clock, counted from before the lease was requested,
        # so this worker stops leading no later than the database says.
        self._valid_until = 0.0
        self._next_check = 0.0
        # Read at scrape time, so a worker that hangs doesn't report an old lease.
        WORKER_IS_LEADER.labels(role=name).set_function(lambda: int(self.is_leader))

    def _now(self, db: Session, now: datetime | None):
        if now is not None:
            return now
        if db.get_bind().dialect.name == "postgresql":
            return func.transaction_timestamp()
        return datetime.now(timezone.utc)

    def try_acquire_or_renew(self, db: Session, *, now: datetime | None = None) -> LeaderStatus:
        """Take the lease if it is free, or extend it if it is already ours.

        The token grows with every new term, also when the same worker gets the
        lease back after it ran out. Renewing in time keeps it.
        """
        current = self._now(db, now)
        # The upsert below locks the row even if it then changes nothing. Most calls
        # come from standbys while somebody leads, and for them a read is enough.
        held_until = db.scalar(
            select(WorkerLease.expires_at).where(
                WorkerLease.name == self.name,
                WorkerLease.owner_id != self.owner_id,
                WorkerLease.expires_at > current,
            )
        )
        if held_until is not None:
            return LeaderStatus(is_leader=False, expires_at=_utc(held_until))

        dialect = postgresql if db.get_bind().dialect.name == "postgresql" else sqlite
        expires_at = current + timedelta(seconds=self.lease_seconds)
        free = WorkerLease.expires_at <= current
        row = db.execute(
            dialect.insert(WorkerLease)
            .values(
                name=self.name,
                owner_id=self.owner_id,
                acquired_at=current,
                expires_at=expires_at,
                fencing_token=1,
            )
            .on_conflict_do_update(
                index_elements=[WorkerLease.name],
                set_={
                    "owner_id": self.owner_id,
                    "acquired_at": case((free, current), else_=WorkerLease.acquired_at),
                    "expires_at": expires_at,
                    "fencing_token": WorkerLease.fencing_token + case((free, 1), else_=0),
                },
                where=free | (WorkerLease.owner_id == self.owner_id),
            )
            .returning(WorkerLease.fencing_token, WorkerLease.expires_at)
        ).one_or_none()
        if row is None:
            return STANDBY
        return LeaderStatus(True, row.fencing_token, _utc(row.expires_at))

    def release(self, db: Session, *, now: datetime | None = None) -> bool:
        """End our own lease now. Never touches the lease of another worker.

        The row stays, because deleting it would start the token at 1 again.
        """
        current = self._now(db, now)
        result = db.execute(
            update(WorkerLease)
            .where(
                WorkerLease.name == self.name,
                WorkerLease.owner_id == self.owner_id,
                WorkerLease.expires_at > current,
            )
            .values(expires_at=current)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    @property
    def is_leader(self) -> bool:
        return self._status.is_leader and time.monotonic() < self._valid_until

    def keep(self, sessions: Callable[[], Session], standby_interval: float) -> bool:
        """Called on every pass of the worker loop. Returns whether this worker leads.

        Asks the database only when needed: a leader after a third of its lease, a
        standby every ``standby_interval`` seconds. A failed check doesn't end a
        lease that is still valid, and never stops the worker.
        """
        started = time.monotonic()
        if started < self._next_check:
            return self.is_leader
        self._next_check = started + standby_interval
        try:
            with suppress_instrumentation(), sessions() as db, db.begin():
                status = self.try_acquire_or_renew(db)
        except Exception as exc:
            logger.warning(
                "worker_leadership_check_failed",
                extra={"lease_name": self.name, "error": type(exc).__name__},
            )
            status = self._status if self.is_leader else STANDBY
        else:
            if status.is_leader:
                self._valid_until = started + self.lease_seconds
                self._next_check = started + self.lease_seconds / 3
        self._change_to(status)
        return self.is_leader

    def step_down(self, sessions: Callable[[], Session]) -> None:
        """Hand over at shutdown, so a standby doesn't have to wait for the lease to end."""
        if not self._status.is_leader:
            return
        try:
            with suppress_instrumentation(), sessions() as db, db.begin():
                released = self.release(db)
        except Exception as exc:
            logger.warning(
                "worker_leadership_release_failed",
                extra={"lease_name": self.name, "error": type(exc).__name__},
            )
            released = False
        self._change_to(STANDBY, event="worker_leadership_released" if released else "worker_leadership_lost")

    def _change_to(self, status: LeaderStatus, event: str = "worker_leadership_lost") -> None:
        before, self._status = self._status, status
        if before.fencing_token == status.fencing_token:
            return
        if before.is_leader:
            self._log(event, before)
            if not status.is_leader and self._on_loss:
                self._on_loss()
        if status.is_leader:
            self._log("worker_leadership_acquired", status)

    def _log(self, event: str, status: LeaderStatus) -> None:
        logger.info(
            event,
            extra={
                "owner_id": str(self.owner_id),
                "lease_name": self.name,
                "fencing_token": status.fencing_token,
            },
        )
