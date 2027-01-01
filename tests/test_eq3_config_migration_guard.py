"""Tests for fractalpus.security.config_migration_guard."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.security.config_migration_guard import (
    MigrationError,
    SnapshotIntegrityError,
    compute_sha384_bytes,
    compute_sha384_file,
    create_pre_migration_snapshot,
    migrate_config_atomic,
    restore_snapshot_verified,
)


def _write_ops_config(tmp_path: Path, payload: dict[str, Any]) -> Path:
    cfg = tmp_path / ".ops" / "fractalpus.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_bytes((json.dumps(payload, indent=2) + "\n").encode("utf-8"))
    return cfg


def test_valid_migration_atomic_no_bom_and_receipt(tmp_path: Path) -> None:
    cfg = _write_ops_config(tmp_path, {"schema_version": 1, "name": "demo"})
    original_bytes = cfg.read_bytes()
    expected_before_sha = compute_sha384_bytes(original_bytes)

    def step_1_to_2(doc: dict[str, Any]) -> dict[str, Any]:
        doc["mode"] = "safe"
        return doc

    def step_2_to_3(doc: dict[str, Any]) -> dict[str, Any]:
        doc["audited"] = True
        return doc

    receipt = migrate_config_atomic(
        cfg,
        steps=[
            (2, 3, step_2_to_3),
            (1, 2, step_1_to_2),
        ],
        validator=lambda doc: None if doc.get("audited") is True else (_ for _ in ()).throw(ValueError("missing audited")),
    )

    migrated_bytes = cfg.read_bytes()
    assert not migrated_bytes.startswith(b"\xef\xbb\xbf")
    migrated = json.loads(migrated_bytes.decode("utf-8"))
    assert migrated == {"schema_version": 3, "name": "demo", "mode": "safe", "audited": True}
    assert receipt.from_version == 1
    assert receipt.to_version == 3
    assert receipt.applied_steps == ((1, 2), (2, 3))
    assert receipt.before_sha384 == expected_before_sha
    assert receipt.after_sha384 == compute_sha384_bytes(migrated_bytes)
    assert receipt.snapshot_path.is_file()
    assert receipt.snapshot_path.read_bytes() == original_bytes
    assert compute_sha384_file(receipt.snapshot_path) == expected_before_sha


def test_failing_validator_restores_exact_original_bytes(tmp_path: Path) -> None:
    cfg = _write_ops_config(tmp_path, {"schema_version": 1, "org_name": "orig"})
    original_bytes = cfg.read_bytes()

    def step_1_to_2(doc: dict[str, Any]) -> dict[str, Any]:
        doc["org_name"] = "changed"
        return doc

    def reject(doc: dict[str, Any]) -> None:
        raise ValueError("validator rejected migrated config")

    with pytest.raises(MigrationError, match="validator rejected migrated config"):
        migrate_config_atomic(
            cfg,
            steps=[(1, 2, step_1_to_2)],
            validator=reject,
        )

    assert cfg.read_bytes() == original_bytes


def test_failing_step_transform_restores_exact_original_bytes(tmp_path: Path) -> None:
    cfg = _write_ops_config(tmp_path, {"schema_version": 1, "org_name": "orig"})
    original_bytes = cfg.read_bytes()

    def boom(doc: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("step transform exploded")

    with pytest.raises(MigrationError, match="step transform exploded"):
        migrate_config_atomic(cfg, steps=[(1, 2, boom)])

    assert cfg.read_bytes() == original_bytes


def test_tampered_snapshot_fails_closed(tmp_path: Path) -> None:
    cfg = _write_ops_config(tmp_path, {"schema_version": 1, "state": "good"})
    original_bytes = cfg.read_bytes()
    snap_path, expected_sha = create_pre_migration_snapshot(cfg)

    # Tamper with the snapshot bytes after creation.
    snap_path.write_bytes(b'{"schema_version": 1, "state": "tampered"}\n')

    with pytest.raises(SnapshotIntegrityError, match="SHA-384 mismatch"):
        restore_snapshot_verified(cfg, snap_path, expected_sha)

    # Original config file must remain untouched.
    assert cfg.read_bytes() == original_bytes


def test_live_entrypoint_migrate_repo_config_safe(tmp_path: Path) -> None:
    from scripts.config_loader import migrate_repo_config_safe

    cfg = _write_ops_config(tmp_path, {"schema_version": 1, "flag": False})

    def enable_flag(doc: dict[str, Any]) -> dict[str, Any]:
        doc["flag"] = True
        return doc

    receipt = migrate_repo_config_safe(
        cfg,
        steps=[(1, 2, enable_flag)],
        validator=lambda doc: None if doc.get("flag") is True else (_ for _ in ()).throw(ValueError("flag off")),
    )

    raw = cfg.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert json.loads(raw.decode("utf-8")) == {"schema_version": 2, "flag": True}
    assert receipt.applied_steps == ((1, 2),)
