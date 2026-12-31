"""Behavioral & fail-closed safety tests for doctor auto-remediation engine."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from fractalpus.doctor_cells import (
    CELL_CHECKS,
    RemediationFinding,
    build_check_registry,
    execute_remediation_plan,
    plan_remediations,
    remediate_findings,
    rollback_remediation,
)
from fractalpus.doctor_cells.auto_remediation_engine import UTF8_BOM


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_doctor_cells_exports_and_dynamic_registry_intact() -> None:
    registry = build_check_registry()
    assert isinstance(registry, dict)
    assert isinstance(CELL_CHECKS, dict)
    assert callable(plan_remediations)
    assert callable(execute_remediation_plan)
    assert callable(remediate_findings)
    assert callable(rollback_remediation)


def test_dry_run_default_leaves_filesystem_untouched(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    bom_file = ops / "state.json"
    original_bytes = UTF8_BOM + b'{"status": "active"}\n'
    bom_file.write_bytes(original_bytes)

    receipt = remediate_findings(
        tmp_path,
        [RemediationFinding(kind="utf8_bom_json", target=".ops/state.json")],
    )
    assert receipt.dry_run is True
    assert receipt.receipt_path is None
    assert len(receipt.actions) == 1
    assert receipt.actions[0].status == "planned"
    assert receipt.actions[0].allowed is True
    # Filesystem must be completely untouched in default dry-run mode
    assert bom_file.read_bytes() == original_bytes
    assert not (ops / "remediation_archive").exists()


def test_strip_utf8_bom_json_and_rollback(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    bom_file = ops / "mission.json"
    original_bytes = UTF8_BOM + b'{"status": "active", "id": 42}\n'
    bom_file.write_bytes(original_bytes)

    receipt = remediate_findings(
        tmp_path,
        [{"kind": "utf8_bom_json", "target": ".ops/mission.json"}],
        dry_run=False,
    )
    assert receipt.dry_run is False
    assert receipt.applied_count == 1
    assert receipt.receipt_path is not None
    assert (tmp_path / receipt.receipt_path).is_file()

    # BOM stripped and JSON valid
    cleaned = bom_file.read_bytes()
    assert not cleaned.startswith(UTF8_BOM)
    assert json.loads(cleaned.decode("utf-8")) == {"status": "active", "id": 42}

    # Rollback restores exact original bytes (including BOM)
    rb = rollback_remediation(tmp_path, receipt.run_id)
    assert ".ops/mission.json" in rb["restored"]
    assert bom_file.read_bytes() == original_bytes


def test_stale_lockfile_remediation_and_live_pid_protection(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()

    # Dead PID lockfile -> archived safely
    stale_lock = ops / "upgrade.lock"
    stale_lock.write_text(json.dumps({"pid": 99999999}), encoding="utf-8")

    # Live PID lockfile (current process) -> rejected fail-closed
    live_lock = ops / "active.lock"
    live_lock.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")

    receipt = remediate_findings(
        tmp_path,
        [
            {"kind": "stale_lockfile", "target": ".ops/upgrade.lock"},
            {"kind": "stale_lockfile", "target": ".ops/active.lock"},
        ],
        dry_run=False,
    )
    assert receipt.applied_count == 1
    assert receipt.rejected_count == 1
    assert not stale_lock.exists()
    assert live_lock.exists()

    # Rollback restores the archived lockfile
    rb = rollback_remediation(tmp_path, receipt.run_id)
    assert ".ops/upgrade.lock" in rb["restored"]
    assert stale_lock.exists()


def test_drifted_checksum_manifest_reconciliation_and_rollback(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    tracked = ops / "config.json"
    tracked.write_text('{"v": 2}\n', encoding="utf-8")
    manifest = ops / "checksums.json"
    original_manifest = {"files": {".ops/config.json": "0" * 64}}
    manifest.write_text(json.dumps(original_manifest), encoding="utf-8")

    receipt = remediate_findings(
        tmp_path,
        [{"kind": "drifted_checksum_manifest", "target": ".ops/checksums.json"}],
        dry_run=False,
    )
    assert receipt.applied_count == 1
    updated = json.loads(manifest.read_text(encoding="utf-8"))
    assert updated["files"][".ops/config.json"] == _sha256(tracked)

    rb = rollback_remediation(tmp_path, receipt.run_id)
    assert ".ops/checksums.json" in rb["restored"]
    restored = json.loads(manifest.read_text(encoding="utf-8"))
    assert restored == original_manifest


def test_orphaned_scratch_dir_archived_and_restored(tmp_path: Path) -> None:
    scratch_run = tmp_path / ".ops" / "scratch" / "old-run-123"
    scratch_run.mkdir(parents=True)
    (scratch_run / "notes.txt").write_text("ephemeral", encoding="utf-8")

    receipt = remediate_findings(
        tmp_path,
        [{"kind": "orphaned_scratch_dir", "target": ".ops/scratch/old-run-123"}],
        dry_run=False,
    )
    assert receipt.applied_count == 1
    assert not scratch_run.exists()
    backup_rel = receipt.actions[0].backup_path
    assert backup_rel is not None
    assert (tmp_path / backup_rel / "notes.txt").read_text(encoding="utf-8") == "ephemeral"

    rb = rollback_remediation(tmp_path, receipt.run_id)
    assert ".ops/scratch/old-run-123" in rb["restored"]
    assert (scratch_run / "notes.txt").read_text(encoding="utf-8") == "ephemeral"


def test_fail_closed_rejections_for_unsafe_targets_and_unknown_kinds(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir()
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (tmp_path / "worktrees" / "wt1").mkdir(parents=True)
    (tmp_path / "worktrees" / "wt1" / ".git").write_text("gitdir: ...\n", encoding="utf-8")
    outside_file = tmp_path / "README.md"
    outside_file.write_text("# readme\n", encoding="utf-8")

    findings = [
        {"kind": "unknown_magic_fix", "target": ".ops/anything.json"},
        {"kind": "utf8_bom_json", "target": ".ops/../README.md"},
        {"kind": "utf8_bom_json", "target": "README.md"},
        {"kind": "orphaned_scratch_dir", "target": ".git"},
        {"kind": "orphaned_scratch_dir", "target": "worktrees/wt1"},
        {"kind": "orphaned_scratch_dir", "target": ".ops"},
        {"kind": "stale_lockfile", "target": ""},
    ]
    receipt = remediate_findings(tmp_path, findings, dry_run=False)
    assert receipt.applied_count == 0
    assert receipt.rejected_count == len(findings)
    assert outside_file.exists()
    assert (tmp_path / ".git" / "config").exists()
    assert (tmp_path / "worktrees" / "wt1").exists()


def test_fail_closed_symlink_escaping_ops_boundary(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    external_dir = tmp_path / "external_secret"
    external_dir.mkdir()
    external_json = external_dir / "secret.json"
    external_json.write_bytes(UTF8_BOM + b'{"secret": true}\n')

    symlink_path = ops / "escape.json"
    try:
        symlink_path.symlink_to(external_json)
    except OSError:
        pytest.skip("symlinks not permitted in this environment")

    receipt = remediate_findings(
        tmp_path,
        [{"kind": "utf8_bom_json", "target": ".ops/escape.json"}],
        dry_run=False,
    )
    assert receipt.applied_count == 0
    assert receipt.rejected_count == 1
    assert receipt.actions[0].reason == "symlink_escapes_ops_boundary"
    # External file remains untouched
    assert external_json.read_bytes().startswith(UTF8_BOM)
