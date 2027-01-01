"""Behavioral tests for stage-verify-swap transactional upgrade integrity verifier."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from fractalpus.doctor_cells.env_parity import CELL_CHECKS
from fractalpus.doctor_cells.transactional_upgrade_verifier import (
    UpgradeTransactionReceipt,
    check_transactional_upgrade_integrity,
    detect_orphaned_staging_artifacts,
    stage_verify_swap,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_stage_verify_swap_happy_path(tmp_path: Path) -> None:
    target = tmp_path / "plugin.json"
    staged = tmp_path / "plugin.json.staging"
    receipt_dir = tmp_path / "receipts"
    old_data = b'{"version": "1.0.0"}\n'
    new_data = b'{"version": "1.1.0"}\n'
    target.write_bytes(old_data)
    staged.write_bytes(new_data)
    expected = _sha256_bytes(new_data)

    seen: list[Path] = []

    def verifier(path: Path) -> bool:
        seen.append(path)
        return path.read_bytes() == new_data

    receipt = stage_verify_swap(
        target,
        staged,
        expected_sha256=expected,
        verifier=verifier,
        receipt_dir=receipt_dir,
        tx_id="happy01",
    )

    assert isinstance(receipt, UpgradeTransactionReceipt)
    assert receipt.status == "committed"
    assert receipt.actual_sha256 == expected
    assert receipt.expected_sha256 == expected
    assert receipt.rollback_reason is None
    assert target.read_bytes() == new_data
    assert not staged.exists()
    assert seen == [staged]

    saved = json.loads((receipt_dir / "tx_happy01.json").read_text(encoding="utf-8"))
    latest = json.loads((receipt_dir / "latest_upgrade_receipt.json").read_text(encoding="utf-8"))
    assert saved == receipt.to_dict()
    assert latest == receipt.to_dict()


def test_stage_verify_swap_sha256_mismatch_rollback(tmp_path: Path) -> None:
    target = tmp_path / "binary.dat"
    staged = tmp_path / "binary.dat.staging"
    receipt_dir = tmp_path / "receipts"
    target.write_bytes(b"stable")
    staged.write_bytes(b"corrupted")

    receipt = stage_verify_swap(
        target,
        staged,
        expected_sha256="0" * 64,
        receipt_dir=receipt_dir,
        tx_id="badsha",
    )

    assert receipt.status == "rolled_back"
    assert receipt.rollback_reason == "sha256_mismatch"
    assert target.read_bytes() == b"stable"
    assert json.loads((receipt_dir / "latest_upgrade_receipt.json").read_text(encoding="utf-8"))["status"] == "rolled_back"


def test_stage_verify_swap_verifier_failure_rollback(tmp_path: Path) -> None:
    target = tmp_path / "config.json"
    staged = tmp_path / "config.json.staging"
    receipt_dir = tmp_path / "receipts"
    target.write_bytes(b'{"ok": true}\n')
    staged.write_bytes(b'{"ok": false}\n')

    receipt = stage_verify_swap(
        target,
        staged,
        verifier=lambda _p: False,
        receipt_dir=receipt_dir,
        tx_id="reject01",
    )

    assert receipt.status == "rolled_back"
    assert receipt.rollback_reason == "verifier_rejected"
    assert target.read_bytes() == b'{"ok": true}\n'

    receipt_exc = stage_verify_swap(
        target,
        staged,
        verifier=lambda _p: (_ for _ in ()).throw(RuntimeError("boom")),
        receipt_dir=receipt_dir,
        tx_id="boom01",
    )
    assert receipt_exc.status == "rolled_back"
    assert receipt_exc.rollback_reason == "verifier_error:RuntimeError"
    assert target.read_bytes() == b'{"ok": true}\n'


def test_stage_verify_swap_failure_restores_target(tmp_path: Path) -> None:
    target = tmp_path / "app.py"
    staged = tmp_path / "app.py.staging"
    target.write_bytes(b"v1")
    staged.write_bytes(b"v2")

    with patch(
        "fractalpus.doctor_cells.transactional_upgrade_verifier.atomic_replace_with_retry",
        side_effect=OSError("disk locked"),
    ):
        receipt = stage_verify_swap(target, staged, tx_id="swaperr")

    assert receipt.status == "rolled_back"
    assert receipt.rollback_reason == "swap_error:OSError"
    assert target.read_bytes() == b"v1"


def test_detect_orphaned_staging_artifacts(tmp_path: Path) -> None:
    assert detect_orphaned_staging_artifacts(tmp_path) == []

    (tmp_path / "leftover.staging").write_bytes(b"x")
    ops_staging = tmp_path / ".ops" / "upgrade_staging"
    ops_staging.mkdir(parents=True)
    (ops_staging / "partial.whl").write_bytes(b"y")
    (tmp_path / ".ops" / "state.upgrade.tmp").write_bytes(b"z")

    orphans = detect_orphaned_staging_artifacts(tmp_path)
    assert "leftover.staging" in orphans
    assert ".ops/upgrade_staging/partial.whl" in orphans
    assert ".ops/state.upgrade.tmp" in orphans


def test_env_parity_doctor_cell_integration(tmp_path: Path) -> None:
    check_fn = CELL_CHECKS["parity.transactional_upgrade_integrity"]
    assert check_fn is check_transactional_upgrade_integrity

    clean_res = check_fn(tmp_path, {})
    assert clean_res["id"] == "parity.transactional_upgrade_integrity"
    assert clean_res["status"] == "ok"

    (tmp_path / "orphan.bak.upgrade").write_bytes(b"old")
    warn_res = check_fn(tmp_path, {})
    assert warn_res["status"] == "warn"
    assert warn_res["evidence"]["orphan_count"] == 1
