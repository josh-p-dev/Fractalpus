"""Tests for multi-workspace DR SHA-384 snapshot & point-in-time restore verifier (FR-1 #9012)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.autopilot.artifact_retention_compactor import (
    verify_compaction_dr_snapshot,
)
from fractalpus.autopilot.dr_snapshot_verifier import (
    SCHEMA_VERSION,
    DRSnapshotError,
    DRSnapshotManifest,
    create_dr_snapshot_manifest,
    verify_point_in_time_restore,
)


def _fixed_dt() -> datetime:
    return datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _write_workspace(root: Path, files: dict[str, bytes]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return root


def _has_utf8_bom(path: Path) -> bool:
    return path.read_bytes().startswith(b"\xef\xbb\xbf")


def test_clean_multi_workspace_snapshot_and_restore(tmp_path: Path) -> None:
    ws_alpha = _write_workspace(
        tmp_path / "ws_alpha",
        {
            "state/mission.json": b'{"status":"active"}\n',
            "logs/run.log": b"ok\n" * 10,
        },
    )
    ws_beta = _write_workspace(
        tmp_path / "ws_beta",
        {
            "notes.txt": b"disaster recovery checkpoint\n",
        },
    )
    manifest_path = tmp_path / "manifest.json"
    receipt_path = tmp_path / "receipt.json"
    staging_root = tmp_path / "staging"

    manifest = create_dr_snapshot_manifest(
        {"alpha": ws_alpha, "beta": ws_beta},
        snapshot_id="snap-clean-001",
        created_at_utc=_fixed_dt(),
        manifest_path=manifest_path,
    )
    assert manifest.schema_version == SCHEMA_VERSION
    assert manifest.workspaces == ("alpha", "beta")
    assert {(e.workspace_id, e.relative_path) for e in manifest.entries} == {
        ("alpha", "logs/run.log"),
        ("alpha", "state/mission.json"),
        ("beta", "notes.txt"),
    }
    assert manifest_path.exists()
    assert not _has_utf8_bom(manifest_path)

    receipt = verify_point_in_time_restore(
        manifest_path,
        {"alpha": ws_alpha, "beta": ws_beta},
        staging_root,
        receipt_path=receipt_path,
        now_utc=_fixed_dt(),
    )
    assert receipt.verified is True
    assert receipt.files_expected == 3
    assert receipt.files_restored == 3
    assert receipt.files_verified == 3
    assert receipt.mismatched_paths == ()
    assert receipt.missing_paths == ()
    assert receipt.rejected_paths == ()
    assert receipt.error is None
    assert receipt_path.exists()
    assert not _has_utf8_bom(receipt_path)

    for entry in manifest.entries:
        restored = staging_root / entry.workspace_id / entry.relative_path
        assert restored.exists()
        assert hashlib.sha384(restored.read_bytes()).hexdigest() == entry.sha384


def test_deterministic_manifest(tmp_path: Path) -> None:
    ws_a = _write_workspace(tmp_path / "a", {"one.txt": b"hello", "sub/two.txt": b"world"})
    ws_b = _write_workspace(tmp_path / "b", {"three.txt": b"!"})

    m1 = create_dr_snapshot_manifest(
        {"beta": ws_b, "alpha": ws_a},
        snapshot_id="snap-det",
        created_at_utc=_fixed_dt(),
    )
    m2 = create_dr_snapshot_manifest(
        {"alpha": ws_a, "beta": ws_b},
        snapshot_id="snap-det",
        created_at_utc=_fixed_dt(),
    )
    assert m1.manifest_sha384 == m2.manifest_sha384
    assert m1.to_dict() == m2.to_dict()


def test_one_byte_tampered_blob_fails_closed(tmp_path: Path) -> None:
    ws = _write_workspace(tmp_path / "ws", {"a.bin": b"abcdef", "b.bin": b"123456"})
    manifest = create_dr_snapshot_manifest(
        {"ws": ws},
        snapshot_id="snap-tamper",
        created_at_utc=_fixed_dt(),
    )
    (ws / "a.bin").write_bytes(b"abcdeg")
    staging = tmp_path / "staging"

    receipt = verify_point_in_time_restore(manifest, {"ws": ws}, staging, now_utc=_fixed_dt())
    assert receipt.verified is False
    assert receipt.mismatched_paths == ("ws/a.bin",)
    assert receipt.files_restored == 0
    assert not staging.exists() or list(staging.iterdir()) == []


def test_missing_source_file_fails_closed(tmp_path: Path) -> None:
    ws = _write_workspace(tmp_path / "ws", {"a.txt": b"keep", "b.txt": b"remove"})
    manifest = create_dr_snapshot_manifest(
        {"ws": ws},
        snapshot_id="snap-missing",
        created_at_utc=_fixed_dt(),
    )
    (ws / "b.txt").unlink()
    staging = tmp_path / "staging"

    receipt = verify_point_in_time_restore(manifest, {"ws": ws}, staging, now_utc=_fixed_dt())
    assert receipt.verified is False
    assert receipt.missing_paths == ("ws/b.txt",)
    assert receipt.files_restored == 0
    assert not staging.exists() or list(staging.iterdir()) == []


def test_traversal_entry_in_manifest_fails_closed(tmp_path: Path) -> None:
    ws = _write_workspace(tmp_path / "ws", {"safe.txt": b"ok"})
    staging = tmp_path / "staging"
    outside = tmp_path / "outside.txt"
    bad_manifest = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": "snap-traversal",
        "created_at_utc": _fixed_dt().isoformat(),
        "workspaces": ["ws"],
        "entries": [
            {
                "workspace_id": "ws",
                "relative_path": "../outside.txt",
                "size_bytes": 2,
                "sha384": hashlib.sha384(b"ok").hexdigest(),
            }
        ],
        "manifest_sha384": "0" * 96,
    }

    receipt = verify_point_in_time_restore(bad_manifest, {"ws": ws}, staging, now_utc=_fixed_dt())
    assert receipt.verified is False
    assert "ws/../outside.txt" in receipt.rejected_paths
    assert not outside.exists()
    assert not staging.exists() or list(staging.iterdir()) == []


def test_absolute_and_drive_prefix_paths_rejected(tmp_path: Path) -> None:
    ws = _write_workspace(tmp_path / "ws", {"safe.txt": b"ok"})
    staging = tmp_path / "staging"
    drive_path = chr(67) + ":/outside/file.txt"
    for bad_rel in ("/etc/passwd", drive_path):
        bad_manifest = {
            "schema_version": SCHEMA_VERSION,
            "snapshot_id": "snap-abs",
            "created_at_utc": _fixed_dt().isoformat(),
            "workspaces": ["ws"],
            "entries": [
                {
                    "workspace_id": "ws",
                    "relative_path": bad_rel,
                    "size_bytes": 2,
                    "sha384": hashlib.sha384(b"ok").hexdigest(),
                }
            ],
            "manifest_sha384": "0" * 96,
        }
        receipt = verify_point_in_time_restore(bad_manifest, {"ws": ws}, staging, now_utc=_fixed_dt())
        assert receipt.verified is False
        assert receipt.files_restored == 0
        assert not staging.exists() or list(staging.iterdir()) == []


def test_tampered_manifest_sha384_fails_closed(tmp_path: Path) -> None:
    ws = _write_workspace(tmp_path / "ws", {"a.txt": b"hello"})
    manifest = create_dr_snapshot_manifest(
        {"ws": ws},
        snapshot_id="snap-digest",
        created_at_utc=_fixed_dt(),
    )
    tampered = dict(manifest.to_dict())
    tampered["manifest_sha384"] = "f" * 96
    staging = tmp_path / "staging"

    receipt = verify_point_in_time_restore(tampered, {"ws": ws}, staging, now_utc=_fixed_dt())
    assert receipt.verified is False
    assert receipt.error is not None
    assert "manifest_sha384" in receipt.error
    assert not staging.exists() or list(staging.iterdir()) == []


def test_duplicate_entry_rejected_in_from_mapping() -> None:
    digest = hashlib.sha384(b"dup").hexdigest()
    dup_manifest = {
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": "snap-dup",
        "created_at_utc": _fixed_dt().isoformat(),
        "workspaces": ["ws"],
        "entries": [
            {"workspace_id": "ws", "relative_path": "dup.txt", "size_bytes": 3, "sha384": digest},
            {"workspace_id": "ws", "relative_path": "dup.txt", "size_bytes": 3, "sha384": digest},
        ],
        "manifest_sha384": "0" * 96,
    }
    with pytest.raises(DRSnapshotError, match="Duplicate entry"):
        DRSnapshotManifest.from_mapping(dup_manifest)


def test_symlink_escape_rejected(tmp_path: Path) -> None:
    outside_file = tmp_path / "secret.txt"
    outside_file.write_bytes(b"secret")
    ws = _write_workspace(tmp_path / "ws", {"normal.txt": b"ok"})
    link_path = ws / "escape.txt"
    try:
        link_path.symlink_to(outside_file)
    except OSError:
        pytest.skip("OS denied symlink creation")

    with pytest.raises(DRSnapshotError, match="symlink escaping workspace"):
        create_dr_snapshot_manifest(
            {"ws": ws},
            snapshot_id="snap-symlink",
            created_at_utc=_fixed_dt(),
        )


def test_compactor_dr_snapshot_wiring(tmp_path: Path) -> None:
    ws = _write_workspace(tmp_path / "ws", {"artifact.log": b"retained log\n"})
    staging = tmp_path / "staging"
    manifest_path = tmp_path / "dr_manifest.json"
    receipt_path = tmp_path / "dr_receipt.json"

    receipt = verify_compaction_dr_snapshot(
        {"ws": ws},
        staging,
        snapshot_id="snap-wire",
        manifest_path=manifest_path,
        receipt_path=receipt_path,
        now_utc=_fixed_dt(),
    )
    assert receipt.verified is True
    assert manifest_path.exists()
    assert receipt_path.exists()
    loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert loaded["verified"] is True
    assert loaded["snapshot_id"] == "snap-wire"
