"""Hash-chain append helper and read-only verifier CLI for audit_logs."""

from __future__ import annotations

import hashlib
import re
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping
from uuid import UUID

from sqlalchemy import event as sa_event, select, text
from sqlalchemy.orm import Session

from app.db.database import SessionLocal
from app.db.models import AuditLog, utcnow
from app.integrity import canonical_payload

GENESIS_HASH = "0" * 64
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_AUDIT_CHAIN_LOCK_SQL = text(
    "SELECT pg_advisory_xact_lock("
    "hashtext('relaygrid.audit_logs.chain:' || current_schema())"
    ")"
)


@dataclass(frozen=True)
class AuditChainFailure:
    """Non-sensitive details for the first detected audit-chain violation."""

    reason: str
    seq: int | None
    id: str | None


@dataclass(frozen=True)
class AuditChainVerificationResult:
    """Outcome of walking the audit_logs hash chain."""

    ok: bool
    checked_count: int
    failure: AuditChainFailure | None = None


def format_audit_timestamp(dt: datetime) -> str:
    """Format a timestamp identically to PostgreSQL UTC microsecond ISO-8601."""
    normalized = (
        dt.replace(tzinfo=timezone.utc)
        if dt.tzinfo is None
        else dt.astimezone(timezone.utc)
    )
    return normalized.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def compute_audit_entry_hash(
    *,
    seq: int,
    audit_id: UUID | str,
    occurred_at: datetime,
    action: str,
    resource_type: str,
    resource_id: str,
    actor_id: str | None,
    request_id: str | None,
    metadata: Mapping[str, str],
    prev_hash: str,
) -> str:
    """Compute the SHA-256 entry hash over canonical audit row fields."""
    canonical = canonical_payload(
        {
            "action": action,
            "actor_id": actor_id,
            "id": str(audit_id),
            "metadata": dict(metadata),
            "occurred_at": format_audit_timestamp(occurred_at),
            "prev_hash": prev_hash,
            "request_id": request_id,
            "resource_id": resource_id,
            "resource_type": resource_type,
            "seq": seq,
        }
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _normalize_audit_timestamp(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _assign_chain_for_batch(session: Session, pending: list[AuditLog]) -> None:
    """Assign gap-free seq, prev_hash, and entry_hash for new AuditLog rows."""
    bind = session.get_bind()
    with session.no_autoflush:
        if bind.dialect.name == "postgresql":
            session.execute(_AUDIT_CHAIN_LOCK_SQL)
        latest = session.execute(
            select(AuditLog.seq, AuditLog.entry_hash)
            .order_by(AuditLog.seq.desc())
            .limit(1)
        ).first()

    if latest is None:
        next_seq = 1
        prev_hash = GENESIS_HASH
    else:
        next_seq = int(latest.seq) + 1
        prev_hash = latest.entry_hash

    for audit_log in pending:
        if audit_log.id is None:
            audit_log.id = uuid.uuid4()
        audit_log.occurred_at = _normalize_audit_timestamp(audit_log.occurred_at)
        audit_log.seq = next_seq
        audit_log.prev_hash = prev_hash
        audit_log.entry_hash = compute_audit_entry_hash(
            seq=next_seq,
            audit_id=audit_log.id,
            occurred_at=audit_log.occurred_at,
            action=audit_log.action,
            resource_type=audit_log.resource_type,
            resource_id=audit_log.resource_id,
            actor_id=audit_log.actor_id,
            request_id=audit_log.request_id,
            metadata=audit_log.audit_metadata or {},
            prev_hash=prev_hash,
        )
        next_seq += 1
        prev_hash = audit_log.entry_hash


def assign_audit_chain_fields(db: Session, audit_log: AuditLog) -> AuditLog:
    """Assign gap-free seq, prev_hash, and entry_hash inside the active transaction.

    On PostgreSQL, acquires a transaction-scoped advisory lock scoped to the
    current schema so concurrent writers serialize and rollbacks leave no gaps.
    """
    _assign_chain_for_batch(db, [audit_log])
    return audit_log


def _populate_audit_log_chain(session: Session, _flush_context, _instances) -> None:
    pending = [
        obj
        for obj in session.new
        if isinstance(obj, AuditLog)
        and (obj.seq is None or obj.prev_hash is None or obj.entry_hash is None)
    ]
    if not pending:
        return
    _assign_chain_for_batch(session, pending)


def register_audit_chain_listener() -> None:
    """Idempotently attach the before_flush hash-chain hook to SQLAlchemy Session."""
    if not sa_event.contains(Session, "before_flush", _populate_audit_log_chain):
        sa_event.listen(Session, "before_flush", _populate_audit_log_chain)


register_audit_chain_listener()


def verify_audit_log_chain(db: Session) -> AuditChainVerificationResult:
    """Verify sequence continuity, chain links, and row digests in ascending seq."""
    rows = db.scalars(select(AuditLog).order_by(AuditLog.seq.asc())).yield_per(500)

    expected_seq = 1
    expected_prev_hash = GENESIS_HASH
    checked = 0

    for row in rows:
        row_id = str(row.id)
        if row.seq != expected_seq:
            return AuditChainVerificationResult(
                ok=False,
                checked_count=checked,
                failure=AuditChainFailure(
                    reason="sequence_gap",
                    seq=row.seq,
                    id=row_id,
                ),
            )
        if not _HEX64_RE.fullmatch(row.prev_hash or "") or (
            row.prev_hash != expected_prev_hash
        ):
            return AuditChainVerificationResult(
                ok=False,
                checked_count=checked,
                failure=AuditChainFailure(
                    reason="prev_hash_mismatch",
                    seq=row.seq,
                    id=row_id,
                ),
            )
        expected_entry_hash = compute_audit_entry_hash(
            seq=row.seq,
            audit_id=row.id,
            occurred_at=row.occurred_at,
            action=row.action,
            resource_type=row.resource_type,
            resource_id=row.resource_id,
            actor_id=row.actor_id,
            request_id=row.request_id,
            metadata=row.audit_metadata or {},
            prev_hash=row.prev_hash,
        )
        if not _HEX64_RE.fullmatch(row.entry_hash or "") or (
            row.entry_hash != expected_entry_hash
        ):
            return AuditChainVerificationResult(
                ok=False,
                checked_count=checked,
                failure=AuditChainFailure(
                    reason="entry_hash_mismatch",
                    seq=row.seq,
                    id=row_id,
                ),
            )

        checked += 1
        expected_seq += 1
        expected_prev_hash = row.entry_hash

    return AuditChainVerificationResult(ok=True, checked_count=checked)


def main() -> int:
    """CLI entrypoint for read-only audit_logs hash-chain verification."""
    with SessionLocal() as db:
        result = verify_audit_log_chain(db)

    if result.ok:
        print(f"audit_log_chain=ok checked={result.checked_count}")
        return 0

    failure = result.failure
    assert failure is not None
    print(
        f"audit_log_chain=failed checked={result.checked_count} "
        f"reason={failure.reason} seq={failure.seq} id={failure.id}"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
