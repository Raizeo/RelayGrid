"""External Ed25519-signed audit-log checkpoint manifest library.

Provides canonical JSON serialization, SHA-256 DER public-key fingerprinting,
Ed25519 signing/verification, key-rotation keyring loading, checkpoint-chain
validation, and atomic 0600 manifest file writes.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

CHECKPOINT_SCHEMA_VERSION = 1
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_PAYLOAD_FIELDS = frozenset(
    {
        "v",
        "key_id",
        "seq_start",
        "seq_end",
        "row_count",
        "head_hash",
        "prev_checkpoint_hash",
        "created_at",
    }
)
_MANIFEST_REQUIRED_FIELDS = _PAYLOAD_FIELDS | {"signature"}


class CheckpointError(Exception):
    """Base error for audit checkpoint operations."""


class CheckpointKeyError(CheckpointError):
    """Raised when signing or trusted verification keys are missing, insecure, or untrusted."""


class CheckpointFormatError(CheckpointError):
    """Raised when a checkpoint manifest is malformed or not canonically encoded."""


class CheckpointSignatureError(CheckpointError):
    """Raised when Ed25519 signature decoding or verification fails."""


class CheckpointChainError(CheckpointError):
    """Raised when checkpoint linkage or database chain verification fails."""


@dataclass(frozen=True)
class CheckpointSigningConfig:
    """Configuration for out-of-band Ed25519 checkpoint signing."""

    # repr=False prevents key path disclosure in logs or tracebacks.
    signing_key_path: Path = field(repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> CheckpointSigningConfig:
        source = os.environ if env is None else env
        raw_path = source.get("AUDIT_CHECKPOINT_SIGNING_KEY_PATH", "").strip()
        if not raw_path:
            raise CheckpointKeyError(
                "AUDIT_CHECKPOINT_SIGNING_KEY_PATH is not set"
            )
        return cls(signing_key_path=Path(raw_path))


def canonical_json_bytes(obj: Mapping[str, Any]) -> bytes:
    """Serialize a mapping to deterministic canonical UTF-8 JSON bytes."""
    return json.dumps(
        obj,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def format_utc_timestamp(dt: datetime | None = None) -> str:
    """Format a datetime as RFC 3339 UTC with microsecond precision."""
    current = datetime.now(timezone.utc) if dt is None else dt
    if current.tzinfo is None:
        normalized = current.replace(tzinfo=timezone.utc)
    else:
        normalized = current.astimezone(timezone.utc)
    return normalized.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_rfc3339_utc(value: Any) -> datetime:
    if not isinstance(value, str) or not value:
        raise CheckpointFormatError("created_at must be a non-empty RFC 3339 UTC string")
    if not (value.endswith("Z") or value.endswith("+00:00")):
        raise CheckpointFormatError("created_at must be in UTC (ending with 'Z' or '+00:00')")
    iso_value = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(iso_value)
    except ValueError as exc:
        raise CheckpointFormatError("created_at is not a valid RFC 3339 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise CheckpointFormatError("created_at must have zero UTC offset")
    return parsed


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))


def public_key_id(public_key: ed25519.Ed25519PublicKey) -> str:
    """Return the 64-char lowercase hex SHA-256 fingerprint of the DER SPKI public key."""
    der = public_key.public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return hashlib.sha256(der).hexdigest()


def check_private_key_permissions(path: Path) -> None:
    """Fail closed if a private key file on POSIX is accessible by group or others."""
    try:
        st = path.stat()
    except OSError as exc:
        raise CheckpointKeyError(f"Signing key file cannot be accessed: {path.name}") from exc

    if not stat.S_ISREG(st.st_mode):
        raise CheckpointKeyError("Signing key path must be a regular file")

    if os.name == "posix" and (st.st_mode & (stat.S_IRWXG | stat.S_IRWXO)):
        raise CheckpointKeyError(
            "Signing key file permissions are too permissive; restrict to 0600 or 0400"
        )


def load_private_key_pem(path: Path) -> ed25519.Ed25519PrivateKey:
    """Load an unencrypted Ed25519 private key from PEM after permission checks."""
    check_private_key_permissions(path)
    try:
        pem_bytes = path.read_bytes()
    except OSError as exc:
        raise CheckpointKeyError("Failed to read signing key file") from exc

    try:
        key = serialization.load_pem_private_key(pem_bytes, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise CheckpointKeyError("Invalid or unsupported Ed25519 private key PEM") from exc

    if not isinstance(key, ed25519.Ed25519PrivateKey):
        raise CheckpointKeyError("Signing key must be an Ed25519 private key")
    return key


def load_public_key_pem(path: Path) -> tuple[str, ed25519.Ed25519PublicKey]:
    """Load an Ed25519 public key from PEM and return (key_id, public_key)."""
    try:
        pem_bytes = path.read_bytes()
    except OSError as exc:
        raise CheckpointKeyError(f"Failed to read public key file: {path.name}") from exc

    try:
        key = serialization.load_pem_public_key(pem_bytes)
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise CheckpointKeyError(f"Invalid Ed25519 public key PEM: {path.name}") from exc

    if not isinstance(key, ed25519.Ed25519PublicKey):
        raise CheckpointKeyError(f"Public key is not Ed25519: {path.name}")
    return public_key_id(key), key


def load_trusted_public_keys(trusted_path: Path) -> dict[str, ed25519.Ed25519PublicKey]:
    """Load one or more trusted Ed25519 public keys from a PEM file or directory."""
    if not trusted_path.exists():
        raise CheckpointKeyError(f"Trusted key path does not exist: {trusted_path}")

    if trusted_path.is_file():
        key_id, key = load_public_key_pem(trusted_path)
        return {key_id: key}

    if trusted_path.is_dir():
        pem_files = sorted(
            p for p in trusted_path.iterdir() if p.is_file() and p.suffix.lower() == ".pem"
        )
        if not pem_files:
            raise CheckpointKeyError(f"No .pem public keys found in directory: {trusted_path}")
        keyring: dict[str, ed25519.Ed25519PublicKey] = {}
        for pem_file in pem_files:
            key_id, key = load_public_key_pem(pem_file)
            keyring[key_id] = key
        return keyring

    raise CheckpointKeyError(f"Trusted key path must be a file or directory: {trusted_path}")


def checkpoint_manifest_hash(manifest: Mapping[str, Any]) -> str:
    """Return the SHA-256 hex digest over the canonical JSON of a full manifest."""
    return hashlib.sha256(canonical_json_bytes(manifest)).hexdigest()


def build_and_sign_manifest(
    *,
    private_key: ed25519.Ed25519PrivateKey,
    seq_start: int,
    seq_end: int,
    head_hash: str,
    prev_checkpoint_hash: str | None = None,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    """Build a canonical v1 checkpoint manifest and sign it with Ed25519."""
    if type(seq_start) is not int or seq_start < 1:
        raise CheckpointFormatError("seq_start must be a positive integer")
    if type(seq_end) is not int or seq_end < seq_start:
        raise CheckpointFormatError("seq_end must be an integer >= seq_start")
    if not _is_hex64(head_hash):
        raise CheckpointFormatError("head_hash must be a 64-character lowercase hex digest")
    if prev_checkpoint_hash is not None and not _is_hex64(prev_checkpoint_hash):
        raise CheckpointFormatError(
            "prev_checkpoint_hash must be None or a 64-character lowercase hex digest"
        )

    payload: dict[str, Any] = {
        "v": CHECKPOINT_SCHEMA_VERSION,
        "key_id": public_key_id(private_key.public_key()),
        "seq_start": seq_start,
        "seq_end": seq_end,
        "row_count": seq_end - seq_start + 1,
        "head_hash": head_hash,
        "prev_checkpoint_hash": prev_checkpoint_hash,
        "created_at": format_utc_timestamp(created_at),
    }
    payload_bytes = canonical_json_bytes(payload)
    raw_sig = private_key.sign(payload_bytes)
    sig_b64 = base64.urlsafe_b64encode(raw_sig).rstrip(b"=").decode("ascii")
    return {**payload, "signature": sig_b64}


def validate_manifest_schema(manifest: Any) -> dict[str, Any]:
    """Validate that a parsed JSON object conforms to checkpoint manifest v1."""
    if not isinstance(manifest, dict):
        raise CheckpointFormatError("Checkpoint manifest must be a JSON object")

    keys = set(manifest.keys())
    if keys != _MANIFEST_REQUIRED_FIELDS:
        missing = sorted(_MANIFEST_REQUIRED_FIELDS - keys)
        extra = sorted(keys - _MANIFEST_REQUIRED_FIELDS)
        raise CheckpointFormatError(
            f"Invalid manifest fields (missing={missing}, extra={extra})"
        )

    if type(manifest["v"]) is not int or manifest["v"] != CHECKPOINT_SCHEMA_VERSION:
        raise CheckpointFormatError(
            f"Unsupported checkpoint schema version: {manifest['v']!r}"
        )

    if not _is_hex64(manifest["key_id"]):
        raise CheckpointFormatError("key_id must be a 64-character lowercase hex digest")

    seq_start = manifest["seq_start"]
    seq_end = manifest["seq_end"]
    row_count = manifest["row_count"]
    if type(seq_start) is not int or seq_start < 1:
        raise CheckpointFormatError("seq_start must be a positive integer")
    if type(seq_end) is not int or seq_end < seq_start:
        raise CheckpointFormatError("seq_end must be an integer >= seq_start")
    if type(row_count) is not int or row_count != (seq_end - seq_start + 1):
        raise CheckpointFormatError("row_count must equal seq_end - seq_start + 1")

    if not _is_hex64(manifest["head_hash"]):
        raise CheckpointFormatError("head_hash must be a 64-character lowercase hex digest")

    prev_hash = manifest["prev_checkpoint_hash"]
    if prev_hash is not None and not _is_hex64(prev_hash):
        raise CheckpointFormatError(
            "prev_checkpoint_hash must be null or a 64-character lowercase hex digest"
        )

    _parse_rfc3339_utc(manifest["created_at"])

    signature = manifest["signature"]
    if not isinstance(signature, str) or not signature:
        raise CheckpointFormatError("signature must be a non-empty base64url string")

    return dict(manifest)


def decode_signature(signature_b64: str) -> bytes:
    """Decode a base64url-encoded 64-byte Ed25519 signature."""
    if not isinstance(signature_b64, str) or not signature_b64:
        raise CheckpointSignatureError("Signature must be a non-empty string")
    if not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", signature_b64):
        raise CheckpointSignatureError("Signature contains invalid base64url characters")
    padded = signature_b64 + ("=" * ((-len(signature_b64)) % 4))
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise CheckpointSignatureError("Signature is not valid base64url") from exc
    if len(raw) != 64:
        raise CheckpointSignatureError(f"Invalid Ed25519 signature length: {len(raw)}")
    return raw


def verify_manifest_offline(
    manifest_bytes: bytes,
    trusted_keys: Mapping[str, ed25519.Ed25519PublicKey],
    *,
    expected_prev_checkpoint_hash: str | None = None,
    check_prev_hash: bool = False,
) -> dict[str, Any]:
    """Validate canonical encoding, schema, trusted key, Ed25519 signature, and optional linkage."""
    try:
        parsed = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CheckpointFormatError("Checkpoint manifest is not valid UTF-8 JSON") from exc

    manifest = validate_manifest_schema(parsed)

    if manifest_bytes != canonical_json_bytes(manifest):
        raise CheckpointFormatError("Checkpoint manifest is not canonically encoded")

    key_id = manifest["key_id"]
    public_key = trusted_keys.get(key_id)
    if public_key is None:
        raise CheckpointKeyError(f"Manifest key_id {key_id} is not in trusted keyring")

    sig_bytes = decode_signature(manifest["signature"])
    payload = {k: manifest[k] for k in _PAYLOAD_FIELDS}
    payload_bytes = canonical_json_bytes(payload)

    try:
        public_key.verify(sig_bytes, payload_bytes)
    except InvalidSignature as exc:
        raise CheckpointSignatureError("Ed25519 signature verification failed") from exc

    if check_prev_hash and manifest["prev_checkpoint_hash"] != expected_prev_checkpoint_hash:
        raise CheckpointChainError(
            "prev_checkpoint_hash mismatch: expected "
            f"{expected_prev_checkpoint_hash!r}, got {manifest['prev_checkpoint_hash']!r}"
        )

    return manifest


def write_manifest_atomic(path: Path, manifest: Mapping[str, Any]) -> None:
    """Write a canonical checkpoint manifest atomically with 0600 permissions on POSIX."""
    data = canonical_json_bytes(manifest)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=".checkpoint-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            if os.name == "posix":
                os.chmod(tmp_path, 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        if os.name == "posix":
            os.chmod(path, 0o600)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
