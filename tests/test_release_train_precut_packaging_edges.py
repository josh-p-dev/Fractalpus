"""Behavioral edge-case tests for precut_hard_gate and packaging_parity_auditor."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.release_train.packaging_parity_auditor import (
    audit_lockfile_surface,
    audit_native_manifest_surface,
    verify_packaging_parity_s0,
)
from fractalpus.release_train.precut_hard_gate import (
    _is_valid_native_s0_receipt,
    run_precut_hard_gate,
    scan_nul_canary,
    verify_precut_invariants_s0,
)


def _write_minimal_pyproject(root: Path, version: str = "1.2.3") -> None:
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "{version}"\n',
        encoding="utf-8",
    )


def test_native_s0_receipt_rejects_inconsistent_fields() -> None:
    assert _is_valid_native_s0_receipt(
        {"ok": True, "verdict": "pass", "version_ok": True, "corrupted_count": 0}
    )
    assert _is_valid_native_s0_receipt(
        {"ok": False, "verdict": "block", "version_ok": False, "corrupted_count": 1}
    )
    # Contradictory verdict vs ok
    assert not _is_valid_native_s0_receipt(
        {"ok": True, "verdict": "block", "version_ok": True, "corrupted_count": 0}
    )
    # Claiming ok=True with version_ok=False
    assert not _is_valid_native_s0_receipt(
        {"ok": True, "verdict": "pass", "version_ok": False, "corrupted_count": 0}
    )
    # Claiming ok=True with non-zero corrupted_count
    assert not _is_valid_native_s0_receipt(
        {"ok": True, "verdict": "pass", "version_ok": True, "corrupted_count": 2}
    )


def test_verify_precut_invariants_rejects_whitespace_versions(tmp_path: Path) -> None:
    clean_file = tmp_path / "ok.txt"
    clean_file.write_text("hello", encoding="utf-8")

    res = verify_precut_invariants_s0(
        "   ",
        "   ",
        [clean_file],
        force_python_fallback=True,
    )
    assert res["ok"] is False
    assert res["verdict"] == "block"
    assert res["version_ok"] is False


def test_scan_nul_canary_records_missing_roots(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    result = scan_nul_canary([missing])
    assert result["missing_roots"] == [str(missing.resolve())]
    assert result["scanned_files"] == 0


def test_precut_hard_gate_blocks_on_missing_scan_root(tmp_path: Path) -> None:
    _write_minimal_pyproject(tmp_path)
    missing = tmp_path / "missing_scan_root"
    report = run_precut_hard_gate(
        tmp_path,
        static_only=True,
        scan_roots=[missing],
    )
    nul_check = report.checks["nul_byte_canary"]
    assert nul_check.passed is False
    assert nul_check.status == "block"
    assert "missing scan root" in nul_check.summary


def test_verify_packaging_parity_s0_flags_missing_actual_version() -> None:
    res = verify_packaging_parity_s0(
        "wheel",
        "1.2.3",
        "",
        [],
        [],
        force_python_fallback=True,
    )
    assert res["ok"] is False
    assert "version_missing" in res["drift_details"]


def test_native_manifest_rejects_non_dict_artifacts_and_files(tmp_path: Path) -> None:
    _write_minimal_pyproject(tmp_path, "1.2.3")
    manifest = tmp_path / "native.json"
    manifest.write_text(
        json.dumps({"version": "1.2.3", "artifacts": ["bad"], "files": "bad"}),
        encoding="utf-8",
    )
    res = audit_native_manifest_surface(tmp_path, manifest)
    assert res.ok is False
    assert "native_manifest_invalid_artifacts" in res.drift_details
    assert "native_manifest_invalid_files" in res.drift_details


def test_lockfile_rejects_non_dict_files_and_hashes(tmp_path: Path) -> None:
    _write_minimal_pyproject(tmp_path, "1.2.3")
    lockfile = tmp_path / "fractalpus.lock.json"
    lockfile.write_text(
        json.dumps({"version": "1.2.3", "files": ["bad"], "hashes": 123}),
        encoding="utf-8",
    )
    res = audit_lockfile_surface(tmp_path, lockfile)
    assert res.ok is False
    assert "lockfile_invalid_files" in res.drift_details
    assert "lockfile_invalid_hashes" in res.drift_details
