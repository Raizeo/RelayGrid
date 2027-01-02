"""Centralized delivery state-transition validation for events and attempts."""

from __future__ import annotations

from datetime import datetime
from typing import Any

EVENT_STATUSES: frozenset[str] = frozenset(
    {"pending", "processing", "retry_scheduled", "delivered", "failed"}
)
TERMINAL_EVENT_STATUSES: frozenset[str] = frozenset({"delivered", "failed"})

ATTEMPT_STATUSES: frozenset[str] = frozenset(
    {"processing", "retry_scheduled", "delivered", "failed", "interrupted"}
)
TERMINAL_ATTEMPT_STATUSES: frozenset[str] = frozenset(
    {"retry_scheduled", "delivered", "failed", "interrupted"}
)

# Legal (current_status -> allowed next_status) maps.
# Note: processing -> processing is permitted for expired-lease reclamation when
# attempts remain; terminal event and finished attempt states are immutable.
EVENT_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"processing"}),
    "retry_scheduled": frozenset({"processing"}),
    "processing": frozenset({"processing", "retry_scheduled", "delivered", "failed"}),
    "delivered": frozenset(),
    "failed": frozenset(),
}

ATTEMPT_TRANSITIONS: dict[str, frozenset[str]] = {
    "processing": frozenset({"retry_scheduled", "delivered", "failed", "interrupted"}),
    "retry_scheduled": frozenset(),
    "delivered": frozenset(),
    "failed": frozenset(),
    "interrupted": frozenset(),
}


class InvalidStateTransitionError(ValueError):
    """Raised when an event or delivery attempt attempts an illegal transition."""

    def __init__(self, entity: str, from_status: str, to_status: str) -> None:
        self.entity = entity
        self.from_status = from_status
        self.to_status = to_status
        super().__init__(
            f"Illegal {entity} state transition: {from_status!r} -> {to_status!r}"
        )


def validate_event_transition(from_status: str, to_status: str) -> str:
    """Validate an event status transition and return ``to_status``."""
    allowed = EVENT_TRANSITIONS.get(from_status)
    if allowed is None or to_status not in allowed:
        raise InvalidStateTransitionError("event", from_status, to_status)
    return to_status


def validate_attempt_transition(from_status: str, to_status: str) -> str:
    """Validate a delivery attempt status transition and return ``to_status``."""
    allowed = ATTEMPT_TRANSITIONS.get(from_status)
    if allowed is None or to_status not in allowed:
        raise InvalidStateTransitionError("delivery_attempt", from_status, to_status)
    return to_status


def transition_event(
    event: Any,
    to_status: str,
    *,
    terminal_at: datetime | None = None,
) -> str:
    """Validate and apply an event state transition.

    Transitions into terminal states (``delivered`` or ``failed``) require an
    explicit ``terminal_at`` timestamp from the caller (typically ``_db_now``).
    """
    validate_event_transition(event.status, to_status)
    if to_status in TERMINAL_EVENT_STATUSES:
        if terminal_at is None:
            raise ValueError(
                f"terminal_at is required when transitioning event to {to_status!r}"
            )
        event.terminal_at = terminal_at
    event.status = to_status
    return to_status


def transition_attempt(attempt: Any, to_status: str) -> str:
    """Validate and apply a delivery attempt state transition."""
    validate_attempt_transition(attempt.status, to_status)
    attempt.status = to_status
    return to_status
