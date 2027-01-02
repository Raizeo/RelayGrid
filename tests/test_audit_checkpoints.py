"""Unit and PostgreSQL integration tests for external Ed25519 audit checkpoints."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.audit_checkpoints import (
    CheckpointChainError,
    CheckpointFormatError,
    CheckpointKeyError,
    CheckpointSignatureError,
    CheckpointSigningConfig,
    build_and_sign_manifest,
    canonical_json_bytes,
    check_private_key_permissions,
    checkpoint_manifest_hash,
    load_private_key_pem,
    load_trusted_public_keys,
    public_key_id,
    verify_manifest_offline,
    write_manifest_atomic,
)
from app.db.audit_checkpoint import (
    EXIT_CHAIN_MISMATCH,
    EXIT_KEY_ERROR,
    EXIT_OK,
    EXIT_SIGNATURE_ERROR,
    GENESIS_HASH,
    main as checkpoint_cli_main,
    verify_db_audit_chain,
)
from app.db.database import Base
from app.db.models import AuditCheckpoint
from app.integrity import canonical_payload


def _generate_ed25519_keypair(
    directory: Path,
    name: str = "signing",
) -> tuple[Path, Path, ed25519.Ed25519PrivateKey, str]:
    private_key = ed25519.Ed25519PrivateKey.generate()
    public_key = private_key.public_key()
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    priv_path = directory / f"{name}_private.pem"
    pub_path = directory / f"{name}_public.pem"
    priv_path.write_bytes(priv_pem)
    pub_path.write_bytes(pub_pem)
    if os.name == "posix":
        os.chmod(priv_path, 0o600)
    return priv_path, pub_path, private_key, public_key_id(public_key)


def _compute_entry_hash(
    *,
    seq: int,
    audit_id: str,
    occurred_at: datetime,
    action: str,
    resource_type: str,
    resource_id: str,
    actor_id: str | None,
    request_id: str | None,
    metadata: dict[str, str],
    prev_hash: str,
) -> str:
    canonical = canonical_payload(
        {
            "action": action,
            "actor_id": actor_id,
            "id": audit_id,
            "metadata": metadata,
            "occurred_at": occurred_at.astimezone(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"
            ),
            "prev_hash": prev_hash,
            "request_id": request_id,
            "resource_id": resource_id,
            "resource_type": resource_type,
            "seq": seq,
        }
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _make_sqlite_chained_session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE audit_logs ADD COLUMN seq INTEGER"))
        conn.execute(text("ALTER TABLE audit_logs ADD COLUMN prev_hash VARCHAR(64)"))
        conn.execute(text("ALTER TABLE audit_logs ADD COLUMN entry_hash VARCHAR(64)"))
    return engine, sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _insert_chained_audit_row(
    session,
    *,
    seq: int,
    prev_hash: str,
    resource_id: str | None = None,
    action: str = "destination.created",
) -> str:
    audit_id = str(uuid4())
    res_id = resource_id or str(uuid4())
    occurred_at = datetime.now(timezone.utc)
    metadata: dict[str, str] = {}
    entry_hash = _compute_entry_hash(
        seq=seq,
        audit_id=audit_id,
        occurred_at=occurred_at,
        action=action,
        resource_type="destination",
        resource_id=res_id,
        actor_id="operator-1",
        request_id=f"req-{seq}",
        metadata=metadata,
        prev_hash=prev_hash,
    )
    session.execute(
        text(
            "INSERT INTO audit_logs "
            "(id, occurred_at, action, resource_type, resource_id, actor_id, "
            "request_id, metadata, seq, prev_hash, entry_hash) "
            "VALUES (:id, :occurred_at, :action, :resource_type, :resource_id, "
            ":actor_id, :request_id, :metadata, :seq, :prev_hash, :entry_hash)"
        ),
        {
            "id": audit_id,
            "occurred_at": occurred_at,
            "action": action,
            "resource_type": "destination",
            "resource_id": res_id,
            "actor_id": "operator-1",
            "request_id": f"req-{seq}",
            "metadata": json.dumps(metadata),
            "seq": seq,
            "prev_hash": prev_hash,
            "entry_hash": entry_hash,
        },
    )
    return entry_hash


def test_canonical_json_determinism():
    a = {"b": 2, "a": 1, "c": {"z": True, "y": None}}
    b = {"c": {"y": None, "z": True}, "a": 1, "b": 2}
    assert canonical_json_bytes(a) == canonical_json_bytes(b)
    assert canonical_json_bytes(a) == b'{"a":1,"b":2,"c":{"y":null,"z":true}}'


def test_signing_config_repr_hides_key_path(tmp_path):
    secret_path = tmp_path / "super-secret-ed25519.pem"
    cfg = CheckpointSigningConfig.from_env(
        {"AUDIT_CHECKPOINT_SIGNING_KEY_PATH": str(secret_path)}
    )
    assert "super-secret-ed25519" not in repr(cfg)
    with pytest.raises(CheckpointKeyError):
        CheckpointSigningConfig.from_env({})


def test_sign_and_verify_happy_path_and_atomic_write(tmp_path):
    priv_path, pub_path, priv_key, key_id = _generate_ed25519_keypair(tmp_path)
    loaded_priv = load_private_key_pem(priv_path)
    assert public_key_id(loaded_priv.public_key()) == key_id

    head_hash = "a" * 64
    manifest = build_and_sign_manifest(
        private_key=priv_key,
        seq_start=1,
        seq_end=5,
        head_hash=head_hash,
        prev_checkpoint_hash=None,
    )
    manifest_path = tmp_path / "cp1.json"
    write_manifest_atomic(manifest_path, manifest)

    if os.name == "posix":
        mode = stat.S_IMODE(manifest_path.stat().st_mode)
        assert mode == 0o600

    trusted = load_trusted_public_keys(pub_path)
    verified = verify_manifest_offline(manifest_path.read_bytes(), trusted)
    assert verified["v"] == 1
    assert verified["key_id"] == key_id
    assert verified["seq_start"] == 1
    assert verified["seq_end"] == 5
    assert verified["row_count"] == 5
    assert verified["head_hash"] == head_hash
    assert verified["prev_checkpoint_hash"] is None
    assert "PRIVATE KEY" not in manifest_path.read_text(encoding="utf-8")


def test_single_byte_tamper_and_malformed_signature_rejected(tmp_path):
    _, pub_path, priv_key, _ = _generate_ed25519_keypair(tmp_path)
    manifest = build_and_sign_manifest(
        private_key=priv_key,
        seq_start=1,
        seq_end=3,
        head_hash="b" * 64,
    )
    raw = canonical_json_bytes(manifest)
    trusted = load_trusted_public_keys(pub_path)

    # Flip one byte in head_hash
    tampered = raw.replace(b'"' + b"b" * 64 + b'"', b'"' + b"c" + b"b" * 63 + b'"')
    assert len(tampered) == len(raw)
    with pytest.raises(CheckpointSignatureError):
        verify_manifest_offline(tampered, trusted)

    # Truncated signature
    bad_sig_manifest = dict(manifest)
    bad_sig_manifest["signature"] = manifest["signature"][:10]
    with pytest.raises(CheckpointSignatureError):
        verify_manifest_offline(canonical_json_bytes(bad_sig_manifest), trusted)

    # Non-canonical JSON formatting
    pretty = json.dumps(manifest, indent=2).encode("utf-8")
    with pytest.raises(CheckpointFormatError):
        verify_manifest_offline(pretty, trusted)


def test_unknown_key_rejected_and_key_rotation_dual_key_verification(tmp_path):
    _, pub_a_path, priv_a, key_id_a = _generate_ed25519_keypair(tmp_path, "key_a")
    _, pub_b_path, priv_b, key_id_b = _generate_ed25519_keypair(tmp_path, "key_b")
    assert key_id_a != key_id_b

    cp1 = build_and_sign_manifest(
        private_key=priv_a,
        seq_start=1,
        seq_end=10,
        head_hash="1" * 64,
        prev_checkpoint_hash=None,
    )
    cp1_hash = checkpoint_manifest_hash(cp1)
    cp2 = build_and_sign_manifest(
        private_key=priv_b,
        seq_start=11,
        seq_end=20,
        head_hash="2" * 64,
        prev_checkpoint_hash=cp1_hash,
    )

    # Key B alone rejects cp1 signed by Key A
    only_b = load_trusted_public_keys(pub_b_path)
    with pytest.raises(CheckpointKeyError):
        verify_manifest_offline(canonical_json_bytes(cp1), only_b)

    # Directory keyring with both Key A and Key B verifies both during rotation
    keyring_dir = tmp_path / "trusted"
    keyring_dir.mkdir()
    (keyring_dir / "key_a.pem").write_bytes(pub_a_path.read_bytes())
    (keyring_dir / "key_b.pem").write_bytes(pub_b_path.read_bytes())
    dual_keys = load_trusted_public_keys(keyring_dir)

    assert verify_manifest_offline(canonical_json_bytes(cp1), dual_keys)["key_id"] == key_id_a
    verified_cp2 = verify_manifest_offline(
        canonical_json_bytes(cp2),
        dual_keys,
        expected_prev_checkpoint_hash=cp1_hash,
        check_prev_hash=True,
    )
    assert verified_cp2["key_id"] == key_id_b

    # Broken checkpoint linkage fails
    with pytest.raises(CheckpointChainError):
        verify_manifest_offline(
            canonical_json_bytes(cp2),
            dual_keys,
            expected_prev_checkpoint_hash="f" * 64,
            check_prev_hash=True,
        )


def test_world_readable_private_key_rejected_on_posix(tmp_path, monkeypatch):
    priv_path, _, _, _ = _generate_ed25519_keypair(tmp_path)
    if os.name == "posix":
        os.chmod(priv_path, 0o644)
        with pytest.raises(CheckpointKeyError, match="permissive"):
            check_private_key_permissions(priv_path)
    else:
        fake_stat = os.stat_result((stat.S_IFREG | 0o644, 0, 0, 1, 0, 0, 100, 0, 0, 0))
        monkeypatch.setattr(os, "name", "posix")
        monkeypatch.setattr(Path, "stat", lambda self: fake_stat)
        with pytest.raises(CheckpointKeyError, match="permissive"):
            check_private_key_permissions(priv_path)


def test_cli_sign_refuses_broken_internal_chain_and_writes_no_manifest(
    tmp_path, monkeypatch, capsys
):
    priv_path, _, _, _ = _generate_ed25519_keypair(tmp_path)
    monkeypatch.setenv("AUDIT_CHECKPOINT_SIGNING_KEY_PATH", str(priv_path))

    engine, factory = _make_sqlite_chained_session_factory()
    try:
        with factory() as db:
            h1 = _insert_chained_audit_row(db, seq=1, prev_hash=GENESIS_HASH)
            _insert_chained_audit_row(db, seq=2, prev_hash=h1)
            # Tamper with row 1's entry_hash
            db.execute(
                text("UPDATE audit_logs SET entry_hash = :bad WHERE seq = 1"),
                {"bad": "e" * 64},
            )
            db.commit()

        out_manifest = tmp_path / "should_not_exist.json"
        rc = checkpoint_cli_main(
            ["sign", "--out", str(out_manifest)],
            session_factory=factory,
        )
        assert rc == EXIT_CHAIN_MISMATCH
        assert not out_manifest.exists()
        captured = capsys.readouterr()
        assert "PRIVATE KEY" not in captured.err
    finally:
        engine.dispose()


def test_cli_exit_codes_offline_and_online_sqlite(tmp_path, monkeypatch):
    priv_path, pub_path, _, _ = _generate_ed25519_keypair(tmp_path, "k1")
    _, other_pub_path, _, _ = _generate_ed25519_keypair(tmp_path, "k2")
    monkeypatch.setenv("AUDIT_CHECKPOINT_SIGNING_KEY_PATH", str(priv_path))

    engine, factory = _make_sqlite_chained_session_factory()
    try:
        with factory() as db:
            h1 = _insert_chained_audit_row(db, seq=1, prev_hash=GENESIS_HASH)
            _insert_chained_audit_row(db, seq=2, prev_hash=h1)
            db.commit()

        cp_path = tmp_path / "cp1.json"
        assert (
            checkpoint_cli_main(
                ["sign", "--out", str(cp_path), "--append-db"],
                session_factory=factory,
            )
            == EXIT_OK
        )
        assert (
            checkpoint_cli_main(
                [
                    "verify",
                    "--manifest",
                    str(cp_path),
                    "--trusted-keys",
                    str(pub_path),
                    "--check-db",
                ],
                session_factory=factory,
            )
            == EXIT_OK
        )
        # Wrong trusted key -> EXIT_KEY_ERROR
        assert (
            checkpoint_cli_main(
                [
                    "verify",
                    "--manifest",
                    str(cp_path),
                    "--trusted-keys",
                    str(other_pub_path),
                ],
                session_factory=factory,
            )
            == EXIT_KEY_ERROR
        )
        # Tampered manifest -> EXIT_SIGNATURE_ERROR
        tampered_path = tmp_path / "tampered.json"
        raw = cp_path.read_bytes()
        tampered_path.write_bytes(raw.replace(b'"row_count":2', b'"row_count":3'))
        assert (
            checkpoint_cli_main(
                [
                    "verify",
                    "--manifest",
                    str(tampered_path),
                    "--trusted-keys",
                    str(pub_path),
                ],
                session_factory=factory,
            )
            == EXIT_SIGNATURE_ERROR
        )
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_postgres_checkpoint_chain_and_full_rewrite_attack_detection(
    postgres, tmp_path, monkeypatch
):
    """End-to-end PG test: chained checkpoints + full-chain rewrite detection."""
    priv_path, pub_path, _, _ = _generate_ed25519_keypair(tmp_path)
    monkeypatch.setenv("AUDIT_CHECKPOINT_SIGNING_KEY_PATH", str(priv_path))

    # Ensure hash-chain columns exist even before #205 migration lands.
    with postgres() as db:
        has_seq = db.execute(
            text(
                "SELECT EXISTS ("
                "  SELECT 1 FROM information_schema.columns "
                "  WHERE table_schema = current_schema() "
                "    AND table_name = 'audit_logs' AND column_name = 'seq'"
                ")"
            )
        ).scalar()
        if not has_seq:
            db.execute(
                text(
                    "ALTER TABLE audit_logs "
                    "ADD COLUMN seq bigint, "
                    "ADD COLUMN prev_hash char(64), "
                    "ADD COLUMN entry_hash char(64)"
                )
            )
            db.commit()

        h1 = _insert_chained_audit_row(db, seq=1, prev_hash=GENESIS_HASH)
        h2 = _insert_chained_audit_row(db, seq=2, prev_hash=h1)
        db.commit()

    cp1_path = tmp_path / "pg_cp1.json"
    assert (
        checkpoint_cli_main(
            ["sign", "--out", str(cp1_path), "--append-db"],
            session_factory=postgres,
        )
        == EXIT_OK
    )

    with postgres() as db:
        h3 = _insert_chained_audit_row(db, seq=3, prev_hash=h2)
        _insert_chained_audit_row(db, seq=4, prev_hash=h3)
        db.commit()

    cp2_path = tmp_path / "pg_cp2.json"
    assert (
        checkpoint_cli_main(
            ["sign", "--out", str(cp2_path), "--append-db"],
            session_factory=postgres,
        )
        == EXIT_OK
    )

    # Online verification passes for both checkpoints
    assert (
        checkpoint_cli_main(
            [
                "verify",
                "--manifest",
                str(cp2_path),
                "--trusted-keys",
                str(pub_path),
                "--prev-manifest",
                str(cp1_path),
                "--check-db",
            ],
            session_factory=postgres,
        )
        == EXIT_OK
    )

    # Verify audit_checkpoints append-only trigger rejects mutation
    with postgres() as db:
        with pytest.raises(IntegrityError):
            db.execute(text("DELETE FROM audit_checkpoints"))
        db.rollback()

        cp_count = db.query(AuditCheckpoint).count()
        assert cp_count == 2

    # Simulate compromised DBA: disable triggers/rules, alter row #1, recompute ALL hashes
    with postgres() as db:
        db.execute(text("DROP RULE IF EXISTS audit_logs_no_update ON audit_logs"))
        db.execute(text("DROP TRIGGER IF EXISTS audit_logs_no_update_delete ON audit_logs"))
        db.execute(
            text("UPDATE audit_logs SET actor_id = 'attacker-rewrote-history' WHERE seq = 1")
        )
        rows = db.execute(
            text(
                "SELECT id, occurred_at, action, resource_type, resource_id, "
                "actor_id, request_id, metadata, seq "
                "FROM audit_logs ORDER BY seq ASC"
            )
        ).mappings().all()
        prev_h = GENESIS_HASH
        for row in rows:
            new_hash = _compute_entry_hash(
                seq=int(row["seq"]),
                audit_id=str(row["id"]),
                occurred_at=row["occurred_at"],
                action=row["action"],
                resource_type=row["resource_type"],
                resource_id=row["resource_id"],
                actor_id=row["actor_id"],
                request_id=row["request_id"],
                metadata=dict(row["metadata"] or {}),
                prev_hash=prev_h,
            )
            db.execute(
                text(
                    "UPDATE audit_logs SET prev_hash = :p, entry_hash = :e WHERE seq = :s"
                ),
                {"p": prev_h, "e": new_hash, "s": int(row["seq"])},
            )
            prev_h = new_hash
        db.commit()

        # Internal chain verification alone PASSES after full-chain rewrite!
        recomputed_rows = verify_db_audit_chain(db)
        assert len(recomputed_rows) == 4

    # External checkpoint verification MUST fail loudly at seq_end!
    rc = checkpoint_cli_main(
        [
            "verify",
            "--manifest",
            str(cp1_path),
            "--trusted-keys",
            str(pub_path),
            "--check-db",
        ],
        session_factory=postgres,
    )
    assert rc == EXIT_CHAIN_MISMATCH
