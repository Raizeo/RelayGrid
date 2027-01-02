"""CLI and database integration for external Ed25519 audit-log checkpoints.

Usage:
    python -m app.db.audit_checkpoint sign --out <manifest.json> [--append-db]
    python -m app.db.audit_checkpoint verify --manifest <manifest.json> --trusted-keys <dir-or-file> [--check-db]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.audit_checkpoints import (
    CheckpointChainError,
    CheckpointError,
    CheckpointFormatError,
    CheckpointKeyError,
    CheckpointSignatureError,
    CheckpointSigningConfig,
    build_and_sign_manifest,
    checkpoint_manifest_hash,
    load_private_key_pem,
    load_trusted_public_keys,
    validate_manifest_schema,
    verify_manifest_offline,
    write_manifest_atomic,
)
from app.db.database import SessionLocal
from app.db.models import AuditCheckpoint
from app.integrity import canonical_payload

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_SIGNATURE_ERROR = 3
EXIT_KEY_ERROR = 4
EXIT_CHAIN_MISMATCH = 5

GENESIS_HASH = "0" * 64
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

SessionFactory = Callable[[], AbstractContextManager[Session]]


@dataclass(frozen=True)
class AuditRow:
    id: UUID | str
    occurred_at: datetime
    action: str
    resource_type: str
    resource_id: str
    actor_id: str | None
    request_id: str | None
    metadata: Mapping[str, Any]
    seq: int
    prev_hash: str
    entry_hash: str


def _format_audit_timestamp(dt: datetime) -> str:
    normalized = (
        dt.replace(tzinfo=timezone.utc)
        if dt.tzinfo is None
        else dt.astimezone(timezone.utc)
    )
    return normalized.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _compute_audit_entry_hash(row: AuditRow) -> str:
    """Compute SHA-256 entry hash matching #205 canonical audit_logs format."""
    try:
        from app.db.verify_audit_log import compute_audit_entry_hash

        return compute_audit_entry_hash(
            seq=row.seq,
            audit_id=row.id,
            occurred_at=row.occurred_at,
            action=row.action,
            resource_type=row.resource_type,
            resource_id=row.resource_id,
            actor_id=row.actor_id,
            request_id=row.request_id,
            metadata=dict(row.metadata),
            prev_hash=row.prev_hash,
        )
    except ImportError:
        canonical = canonical_payload(
            {
                "action": row.action,
                "actor_id": row.actor_id,
                "id": str(row.id),
                "metadata": dict(row.metadata),
                "occurred_at": _format_audit_timestamp(row.occurred_at),
                "prev_hash": row.prev_hash,
                "request_id": row.request_id,
                "resource_id": row.resource_id,
                "resource_type": row.resource_type,
                "seq": row.seq,
            }
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_occurred_at(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        iso = value[:-1] + "+00:00" if value.endswith("Z") else value
        return datetime.fromisoformat(iso)
    raise CheckpointChainError("Invalid occurred_at value in audit_logs")


def _parse_metadata(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        parsed = json.loads(value)
        if isinstance(parsed, dict):
            return parsed
    raise CheckpointChainError("Invalid metadata value in audit_logs")


def _fetch_audit_rows(session: Session, *, up_to_seq: int | None = None) -> list[AuditRow]:
    sql = (
        "SELECT id, occurred_at, action, resource_type, resource_id, "
        "actor_id, request_id, metadata, seq, prev_hash, entry_hash "
        "FROM audit_logs "
    )
    params: dict[str, Any] = {}
    if up_to_seq is not None:
        sql += "WHERE seq <= :up_to_seq "
        params["up_to_seq"] = up_to_seq
    sql += "ORDER BY seq ASC"

    try:
        result = session.execute(text(sql), params).mappings().all()
    except SQLAlchemyError as exc:
        raise CheckpointError(
            "Failed to query hash-chained audit_logs (ensure #205 migration is applied)"
        ) from exc

    rows: list[AuditRow] = []
    for item in result:
        rows.append(
            AuditRow(
                id=item["id"],
                occurred_at=_parse_occurred_at(item["occurred_at"]),
                action=item["action"],
                resource_type=item["resource_type"],
                resource_id=item["resource_id"],
                actor_id=item["actor_id"],
                request_id=item["request_id"],
                metadata=_parse_metadata(item["metadata"]),
                seq=int(item["seq"]),
                prev_hash=item["prev_hash"],
                entry_hash=item["entry_hash"],
            )
        )
    return rows


def verify_db_audit_chain(
    session: Session,
    *,
    up_to_seq: int | None = None,
) -> list[AuditRow]:
    """Fetch audit_logs and verify gap-free SHA-256 chain continuity."""
    rows = _fetch_audit_rows(session, up_to_seq=up_to_seq)
    expected_seq = 1
    expected_prev_hash = GENESIS_HASH

    for row in rows:
        if row.seq != expected_seq:
            raise CheckpointChainError(
                f"Internal audit_logs sequence gap at seq={row.seq} (expected {expected_seq})"
            )
        if not _HEX64_RE.fullmatch(row.prev_hash or "") or row.prev_hash != expected_prev_hash:
            raise CheckpointChainError(
                f"Internal audit_logs prev_hash mismatch at seq={row.seq}"
            )
        expected_entry_hash = _compute_audit_entry_hash(row)
        if not _HEX64_RE.fullmatch(row.entry_hash or "") or row.entry_hash != expected_entry_hash:
            raise CheckpointChainError(
                f"Internal audit_logs entry_hash mismatch at seq={row.seq}"
            )
        expected_seq += 1
        expected_prev_hash = row.entry_hash

    return rows


def _load_manifest_file(path: Path) -> tuple[bytes, dict[str, Any]]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CheckpointError(f"Failed to read manifest file: {path}") from exc
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CheckpointFormatError("Manifest file is not valid UTF-8 JSON") from exc
    return raw, validate_manifest_schema(parsed)


def run_sign(
    *,
    out_path: Path,
    append_db: bool = False,
    prev_manifest_path: Path | None = None,
    session_factory: SessionFactory = SessionLocal,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate internal audit chain, sign an external Ed25519 checkpoint, and write atomically."""
    config = CheckpointSigningConfig.from_env(env)
    private_key = load_private_key_pem(config.signing_key_path)

    with session_factory() as db:
        rows = verify_db_audit_chain(db)
        if not rows:
            raise CheckpointChainError("Cannot create checkpoint: audit_logs is empty")

        if prev_manifest_path is not None:
            _, prev_manifest = _load_manifest_file(prev_manifest_path)
            seq_start = prev_manifest["seq_end"] + 1
            prev_checkpoint_hash: str | None = checkpoint_manifest_hash(prev_manifest)
        else:
            latest_cp = db.execute(
                select(AuditCheckpoint.seq_end, AuditCheckpoint.manifest_hash).order_by(
                    AuditCheckpoint.seq_end.desc()
                )
            ).first()
            if latest_cp is not None:
                seq_start = int(latest_cp[0]) + 1
                prev_checkpoint_hash = str(latest_cp[1])
            else:
                seq_start = 1
                prev_checkpoint_hash = None

        latest_seq = rows[-1].seq
        if latest_seq < seq_start:
            raise CheckpointChainError(
                f"No new audit_logs rows since seq={seq_start - 1} (latest seq={latest_seq})"
            )

        manifest = build_and_sign_manifest(
            private_key=private_key,
            seq_start=seq_start,
            seq_end=latest_seq,
            head_hash=rows[-1].entry_hash,
            prev_checkpoint_hash=prev_checkpoint_hash,
        )

        if append_db:
            created_dt = datetime.fromisoformat(
                manifest["created_at"].replace("Z", "+00:00")
            )
            record = AuditCheckpoint(
                checkpoint_id=uuid.uuid4(),
                seq_start=manifest["seq_start"],
                seq_end=manifest["seq_end"],
                row_count=manifest["row_count"],
                head_hash=manifest["head_hash"],
                prev_checkpoint_hash=manifest["prev_checkpoint_hash"],
                manifest_hash=checkpoint_manifest_hash(manifest),
                key_id=manifest["key_id"],
                signature=manifest["signature"],
                created_at=created_dt,
            )
            db.add(record)
            db.commit()

    write_manifest_atomic(out_path, manifest)
    return manifest


def run_verify(
    *,
    manifest_path: Path,
    trusted_keys_path: Path,
    check_db: bool = False,
    prev_manifest_path: Path | None = None,
    session_factory: SessionFactory = SessionLocal,
) -> dict[str, Any]:
    """Verify a checkpoint manifest offline and optionally against live PostgreSQL audit_logs."""
    trusted_keys = load_trusted_public_keys(trusted_keys_path)
    try:
        manifest_bytes = manifest_path.read_bytes()
    except OSError as exc:
        raise CheckpointError(f"Failed to read manifest file: {manifest_path}") from exc

    expected_prev_hash: str | None = None
    check_prev = False
    if prev_manifest_path is not None:
        _, prev_manifest = _load_manifest_file(prev_manifest_path)
        expected_prev_hash = checkpoint_manifest_hash(prev_manifest)
        check_prev = True

    manifest = verify_manifest_offline(
        manifest_bytes,
        trusted_keys,
        expected_prev_checkpoint_hash=expected_prev_hash,
        check_prev_hash=check_prev,
    )

    if check_db:
        seq_end = manifest["seq_end"]
        with session_factory() as db:
            rows = verify_db_audit_chain(db, up_to_seq=seq_end)
        if len(rows) < seq_end or rows[-1].seq != seq_end:
            actual_end = rows[-1].seq if rows else 0
            raise CheckpointChainError(
                f"Database audit_logs ends at seq={actual_end}, expected at least seq_end={seq_end}"
            )
        db_head_hash = rows[seq_end - 1].entry_hash
        if db_head_hash != manifest["head_hash"]:
            raise CheckpointChainError(
                f"Database head_hash mismatch at seq_end={seq_end}: "
                f"db={db_head_hash}, manifest={manifest['head_hash']}"
            )

    return manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.db.audit_checkpoint",
        description="Sign and verify external Ed25519 audit-log checkpoints.",
        epilog=(
            "Exit codes: 0 valid, 1 operational/config error, 2 invalid arguments, "
            "3 signature/format failure, 4 untrusted/missing key, 5 chain/DB mismatch."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    sign_parser = subparsers.add_parser(
        "sign",
        help="Validate internal audit_logs chain and emit an Ed25519-signed checkpoint manifest.",
    )
    sign_parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="Output path for the signed checkpoint manifest JSON (written atomically, 0600).",
    )
    sign_parser.add_argument(
        "--append-db",
        action="store_true",
        help="Also record checkpoint metadata (never private keys) in audit_checkpoints.",
    )
    sign_parser.add_argument(
        "--prev-manifest",
        type=Path,
        default=None,
        help="Previous checkpoint manifest to chain from (overrides DB lookup).",
    )

    verify_parser = subparsers.add_parser(
        "verify",
        help="Verify a checkpoint manifest offline and optionally against PostgreSQL.",
    )
    verify_parser.add_argument(
        "--manifest",
        required=True,
        type=Path,
        help="Path to the signed checkpoint manifest JSON.",
    )
    verify_parser.add_argument(
        "--trusted-keys",
        required=True,
        type=Path,
        help="Path to a trusted Ed25519 public key PEM file or directory of .pem files.",
    )
    verify_parser.add_argument(
        "--check-db",
        action="store_true",
        help="Also verify live PostgreSQL audit_logs prefix chain and head_hash at seq_end.",
    )
    verify_parser.add_argument(
        "--prev-manifest",
        type=Path,
        default=None,
        help="Previous checkpoint manifest to verify prev_checkpoint_hash linkage against.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    session_factory: SessionFactory = SessionLocal,
) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.command == "sign":
            manifest = run_sign(
                out_path=args.out,
                append_db=args.append_db,
                prev_manifest_path=args.prev_manifest,
                session_factory=session_factory,
            )
            print(
                f"checkpoint=signed seq_start={manifest['seq_start']} "
                f"seq_end={manifest['seq_end']} row_count={manifest['row_count']} "
                f"key_id={manifest['key_id']} head_hash={manifest['head_hash']} "
                f"out={args.out}"
            )
            return EXIT_OK

        if args.command == "verify":
            manifest = run_verify(
                manifest_path=args.manifest,
                trusted_keys_path=args.trusted_keys,
                check_db=args.check_db,
                prev_manifest_path=args.prev_manifest,
                session_factory=session_factory,
            )
            mode = "online" if args.check_db else "offline"
            print(
                f"checkpoint=verified mode={mode} seq_start={manifest['seq_start']} "
                f"seq_end={manifest['seq_end']} key_id={manifest['key_id']}"
            )
            return EXIT_OK

        return EXIT_ERROR
    except (CheckpointFormatError, CheckpointSignatureError) as exc:
        print(f"checkpoint=failed reason={exc}", file=sys.stderr)
        return EXIT_SIGNATURE_ERROR
    except CheckpointKeyError as exc:
        print(f"checkpoint=failed reason={exc}", file=sys.stderr)
        return EXIT_KEY_ERROR
    except CheckpointChainError as exc:
        print(f"checkpoint=failed reason={exc}", file=sys.stderr)
        return EXIT_CHAIN_MISMATCH
    except CheckpointError as exc:
        print(f"checkpoint=failed reason={exc}", file=sys.stderr)
        return EXIT_ERROR
    except SQLAlchemyError:
        print("checkpoint=failed reason=database error", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
