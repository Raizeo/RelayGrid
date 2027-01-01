"""PostgreSQL wake-ups are hints. The events table remains the queue."""

import logging
import time
from contextlib import closing
from threading import Event

import psycopg
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.database import build_engine_connect_args

logger = logging.getLogger("relaygrid.worker")


def notify_workers(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        # PostgreSQL delivers NOTIFY only on commit and discards it on rollback.
        db.execute(text("NOTIFY relaygrid_pending"))


class WorkerListener:
    def __init__(self, database_url: str):
        self.url = database_url
        self.connection: psycopg.Connection | None = None

    def listen(self) -> None:
        if self.connection is not None or not self.url.startswith("postgresql"):
            return
        try:
            self.connection = psycopg.connect(
                self.url.replace("postgresql+psycopg://", "postgresql://", 1),
                autocommit=True,
                **build_engine_connect_args(self.url),
            )
            self.connection.execute("LISTEN relaygrid_pending")
        except psycopg.Error:
            self.close()
            logger.warning("worker_listen_failed")

    def wait(self, stop: Event, interval: float) -> None:
        if self.connection is None:
            stop.wait(interval)
            return
        deadline = time.monotonic() + interval
        try:
            while not stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                # Bound shutdown latency without querying the queue on every tick.
                with closing(
                    self.connection.notifies(timeout=min(remaining, 0.5))
                ) as notices:
                    if next(notices, None) is not None:
                        return
        except psycopg.Error:
            self.close()
            logger.warning("worker_listener_disconnected")

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None
