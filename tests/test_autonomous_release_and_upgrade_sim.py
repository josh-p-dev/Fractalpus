"""Tests for Lane P8-4 (#4898): Autonomous Micro-Release & Downstream Auto-Upgrade Simulator."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.commands import discover_commands
from fractalpus.commands.release_sim_cmd import COMMAND_SPEC, main
from fractalpus.release_train.autonomous_release_sim import (
    compute_manifest,
    run_autonomous_release_sim,
    verify_manifest_fail_closed,
)


def test_release_sim_cli_end_to_end_and_registry(tmp_path: Path) -> None:
    registry = discover_commands()
    assert "release-sim" in registry
    assert registry["release-sim"].name == COMMAND_SPEC.name
    assert registry["release-sim"].group == "release"

    workspace = tmp_path / "sim-ok"
    cmd_path = Path(__file__).resolve().parents[1] / "fractalpus" / "commands" / "release_sim_cmd.py"
    proc = subprocess.run(
        [sys.executable, str(cmd_path), "--json", "--workspace", str(workspace)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout)

    assert data["ok"] is True
    assert data["status"] == "passed"
    assert data["rolled_back"] is False
    assert data["tag"] == "v7.25.0"
    assert data["receipt_chain_valid"] is True
    assert len(data["stages"]) == 5
    stage_names = [s["stage"] for s in data["stages"]]
    assert stage_names == [
        "main_green",
        "monotonic_ratchet_gate",
        "clean_room_crucible",
        "tag_and_manifest",
        "downstream_auto_upgrade_and_canary",
    ]
    assert len(data["manifest"]["manifest_sha256"]) == 64
    assert len(data["receipt_chain"]) == 5


def test_release_sim_inject_canary_failure_rolls_back(tmp_path: Path, capsys) -> None:
    workspace = tmp_path / "sim-rollback"
    exit_code = main(
        ["--json", "--inject-canary-failure", "--workspace", str(workspace)]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)

    assert data["ok"] is True
    assert data["status"] == "rolled_back_verified"
    assert data["rolled_back"] is True
    assert data["receipt_chain_valid"] is True

    active_version = (workspace / "downstream_consumer" / "active" / "VERSION").read_text(
        encoding="utf-8"
    ).strip()
    assert active_version == "7.24.0"

    rollback_receipts = [
        r for r in data["receipt_chain"] if r["stage"] == "transactional_rollback"
    ]
    assert len(rollback_receipts) == 1
    assert rollback_receipts[0]["status"] == "verified"
    assert rollback_receipts[0]["payload"]["byte_for_byte_restored"] is True


def test_release_sim_fail_closed_non_monotonic_and_ratchet_regression(tmp_path: Path) -> None:
    non_mono = run_autonomous_release_sim(
        from_version="7.25.0",
        to_version="7.25.0",
        workspace=tmp_path / "non-mono",
    )
    assert non_mono["ok"] is False
    assert non_mono["status"] == "failed_closed"
    assert "Non-monotonic" in (non_mono["error"] or "")

    regressed = run_autonomous_release_sim(
        from_version="7.24.0",
        to_version="7.25.0",
        workspace=tmp_path / "regressed",
        ratchet_baseline={"tests_passed": 100, "coverage_pct": 92.0, "lint_errors": 0},
        ratchet_candidate={"tests_passed": 99, "coverage_pct": 92.0, "lint_errors": 1},
    )
    assert regressed["ok"] is False
    assert regressed["status"] == "failed_closed"
    assert "Ratchet metric regression" in (regressed["error"] or "")


def test_release_sim_fail_closed_tampered_or_missing_manifest_digest(tmp_path: Path) -> None:
    workspace = tmp_path / "tampered"
    artifact_dir = workspace / "artifact"
    artifact_dir.mkdir(parents=True)
    (artifact_dir / "VERSION").write_text("7.25.0\n", encoding="utf-8")
    good_manifest = compute_manifest(artifact_dir, "7.25.0")

    # Verify good manifest passes
    verify_manifest_fail_closed(artifact_dir, good_manifest)

    # Tampered digest fails closed in simulator
    bad_manifest = dict(good_manifest)
    bad_manifest["manifest_sha256"] = "a" * 64
    result = run_autonomous_release_sim(
        from_version="7.24.0",
        to_version="7.25.0",
        workspace=workspace,
        tampered_manifest=bad_manifest,
    )
    assert result["ok"] is False
    assert result["status"] == "failed_closed"
    assert "mismatch" in (result["error"] or "").lower()

    # Missing digest fails closed in simulator
    missing_manifest = dict(good_manifest)
    missing_manifest.pop("manifest_sha256")
    result_missing = run_autonomous_release_sim(
        from_version="7.24.0",
        to_version="7.25.0",
        workspace=tmp_path / "missing-digest",
        tampered_manifest=missing_manifest,
    )
    assert result_missing["ok"] is False
    assert result_missing["status"] == "failed_closed"
    assert "missing" in (result_missing["error"] or "").lower()
