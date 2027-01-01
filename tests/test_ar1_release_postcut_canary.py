"""Tests for End-to-End Release Post-Cut Canary (AR-1 #8052)."""

from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path

from fractalpus.commands.release_precut_gate_cmd import main as release_precut_gate_main
from fractalpus.upgrade_cells.release_postcut_canary import (
    POSTCUT_CANARY_SCHEMA_VERSION,
    check_latency_budget,
    run_release_postcut_canary,
    scan_double_lock_files,
    scan_shadow_binaries,
)


def _make_synthetic_wheel(dest: Path, module_name: str, source: str) -> Path:
    wheel_path = dest / f"{module_name}-0.1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel_path, "w") as zf:
        zf.writestr(f"{module_name}.py", source)
    return wheel_path


def test_clean_wheel_import_and_receipt_pass(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    scan_dir = tmp_path / "scan"
    scan_dir.mkdir()
    wheel = _make_synthetic_wheel(tmp_path, "ar1_canary_probe", "VALUE = 42\n")
    receipt = tmp_path / "receipts" / "postcut.json"

    before_cwd = Path.cwd()
    before_env = dict(os.environ)
    report = run_release_postcut_canary(
        repo,
        wheel_path=wheel,
        import_module="ar1_canary_probe",
        upgrade_latency_ms=120.5,
        latency_budget_ms=500.0,
        scan_roots=[scan_dir],
        receipt_path=receipt,
    )
    assert Path.cwd() == before_cwd
    assert dict(os.environ) == before_env

    assert report["passed"] is True
    assert report["schema_version"] == POSTCUT_CANARY_SCHEMA_VERSION
    assert report["honesty_level"] == "live_verified"
    assert report["checks"]["clean_wheel_import"]["ok"] is True
    assert report["checks"]["clean_wheel_import"]["cwd_outside_repo"] is True
    assert report["checks"]["clean_wheel_import"]["temp_dir_cleaned"] is True
    assert report["checks"]["latency_budget"]["status"] == "passed"
    assert report["checks"]["double_lock_files"]["count"] == 0
    assert report["checks"]["shadow_binaries"]["count"] == 0

    assert receipt.is_file()
    persisted = json.loads(receipt.read_text(encoding="utf-8"))
    assert persisted["passed"] is True
    assert persisted["schema_version"] == POSTCUT_CANARY_SCHEMA_VERSION


def test_broken_wheel_import_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    wheel = _make_synthetic_wheel(
        tmp_path,
        "ar1_broken_probe",
        "raise RuntimeError('boom')\n",
    )
    report = run_release_postcut_canary(
        repo,
        wheel_path=wheel,
        import_module="ar1_broken_probe",
        scan_roots=[repo],
    )
    assert report["passed"] is False
    assert report["checks"]["clean_wheel_import"]["ok"] is False
    assert report["checks"]["clean_wheel_import"]["temp_dir_cleaned"] is True


def test_latency_budget_skipped_and_exceeded() -> None:
    skipped = check_latency_budget()
    assert skipped["ok"] is True
    assert skipped["status"] == "skipped"

    exceeded = check_latency_budget(upgrade_latency_ms=900.0, latency_budget_ms=500.0)
    assert exceeded["ok"] is False
    assert exceeded["status"] == "failed"


def test_double_lock_files_detected_and_git_skipped(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "ignored.lock.lock").write_text("x", encoding="utf-8")

    nested = tmp_path / "sub"
    nested.mkdir()
    bad = nested / "state.LOCK.LOCK"
    bad.write_text("x", encoding="utf-8")

    result = scan_double_lock_files([tmp_path])
    assert result["ok"] is False
    assert result["count"] == 1
    assert result["paths"] == [str(bad)]


def test_shadow_binaries_detected_and_git_skipped(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "fractalpus.exe").write_text("x", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shadow = bin_dir / "fractalpus.bak.1"
    shadow.write_text("x", encoding="utf-8")

    result = scan_shadow_binaries([tmp_path])
    assert result["ok"] is False
    assert result["count"] == 1
    assert result["paths"] == [str(shadow)]


def test_cli_postcut_json_pass_and_fail(tmp_path: Path, capsys) -> None:
    wheel = _make_synthetic_wheel(tmp_path, "ar1_cli_probe", "OK = True\n")
    receipt = tmp_path / "cli_receipt.json"
    rc = release_precut_gate_main(
        [
            "postcut",
            "--repo-root",
            str(tmp_path),
            "--wheel",
            str(wheel),
            "--import-module",
            "ar1_cli_probe",
            "--scan-root",
            str(tmp_path),
            "--latency-ms",
            "100",
            "--latency-budget-ms",
            "200",
            "--receipt",
            str(receipt),
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert receipt.is_file()

    (tmp_path / "oops.lock.lock").write_text("bad", encoding="utf-8")
    rc_fail = release_precut_gate_main(
        [
            "postcut",
            "--repo-root",
            str(tmp_path),
            "--wheel",
            str(wheel),
            "--import-module",
            "ar1_cli_probe",
            "--scan-root",
            str(tmp_path),
            "--json",
        ]
    )
    assert rc_fail == 1
    payload_fail = json.loads(capsys.readouterr().out)
    assert payload_fail["passed"] is False
    assert payload_fail["checks"]["double_lock_files"]["count"] == 1
