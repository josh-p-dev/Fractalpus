"""Behavioral tests for ZY-3 Enrolled-Fleet Dry-Run Convergence Canary (#7916)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.commands.fleet_upgrade_verify_cmd import (
    cmd_fleet_upgrade_verify,
    register_parser,
)
from fractalpus.upgrade_cells.enrolled_fleet_canary import (
    CANARY_SCHEMA_VERSION,
    audit_repo_canary,
    run_enrolled_fleet_canary,
)


def _seed_healthy_repo(root: Path, version: str = "5.21.42") -> Path:
    ops = root / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "context_thresholds": {
                    "warn_threshold": 0.75,
                    "compact_threshold": 0.85,
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (ops / "fractalpus.lock.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "version": version,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    scripts = root / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "helper.py").write_text("# benign helper script\n", encoding="utf-8")
    return root


def _build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser()
    sub = root.add_subparsers(dest="command")
    register_parser(sub)
    return root


def test_healthy_enrolled_repo_passes_canary(tmp_path: Path) -> None:
    repo = _seed_healthy_repo(tmp_path / "healthy", version="5.21.42")
    report = run_enrolled_fleet_canary(repos=[repo], target_version="v5.21.42")

    assert report["schema_version"] == CANARY_SCHEMA_VERSION
    assert report["ok"] is True
    assert report["dry_run"] is True
    assert report["fleet_size"] == 1
    assert report["passed_count"] == 1
    assert report["failed_count"] == 0
    assert report["findings"] == []

    item = report["repos"][0]
    assert item["ok"] is True
    assert item["repo_exists"] is True
    assert item["thresholds_ok"] is True
    assert item["lockfile_ok"] is True
    assert item["shadow_free_ok"] is True
    assert item["shadow_binaries"] == []
    assert item["errors"] == []


def test_threshold_drift_and_missing_fail_closed(tmp_path: Path) -> None:
    drifted = _seed_healthy_repo(tmp_path / "drifted", version="5.21.42")
    (drifted / ".ops" / "fractalpus.json").write_text(
        json.dumps({"warn_threshold": 0.60, "compact_threshold": 0.90}),
        encoding="utf-8",
    )
    drifted_res = audit_repo_canary(drifted, "5.21.42")
    assert drifted_res["ok"] is False
    assert drifted_res["thresholds_ok"] is False
    assert any(f["code"] == "thresholds_drift" for f in drifted_res["findings"])

    missing = _seed_healthy_repo(tmp_path / "missing", version="5.21.42")
    (missing / ".ops" / "fractalpus.json").write_text(
        json.dumps({"project": "demo"}),
        encoding="utf-8",
    )
    missing_res = audit_repo_canary(missing, "5.21.42")
    assert missing_res["ok"] is False
    assert missing_res["thresholds_ok"] is False
    assert any(f["code"] == "thresholds_missing" for f in missing_res["findings"])


def test_lockfile_stale_corrupt_and_missing_fail_closed(tmp_path: Path) -> None:
    stale = _seed_healthy_repo(tmp_path / "stale", version="5.20.0")
    stale_res = audit_repo_canary(stale, "5.21.42")
    assert stale_res["ok"] is False
    assert stale_res["lockfile_ok"] is False
    assert any(f["code"] == "lockfile_version_drift" for f in stale_res["findings"])

    corrupt = _seed_healthy_repo(tmp_path / "corrupt", version="5.21.42")
    (corrupt / ".ops" / "fractalpus.lock.json").write_text("{not-json", encoding="utf-8")
    corrupt_res = audit_repo_canary(corrupt, "5.21.42")
    assert corrupt_res["ok"] is False
    assert corrupt_res["lockfile_ok"] is False
    assert any(f["code"] == "lockfile_corrupt" for f in corrupt_res["findings"])

    missing = _seed_healthy_repo(tmp_path / "missing", version="5.21.42")
    (missing / ".ops" / "fractalpus.lock.json").unlink()
    missing_res = audit_repo_canary(missing, "5.21.42")
    assert missing_res["ok"] is False
    assert missing_res["lockfile_ok"] is False
    assert any(f["code"] == "lockfile_missing" for f in missing_res["findings"])


def test_disguised_shadow_binary_fails_closed_without_false_positive(tmp_path: Path) -> None:
    repo = _seed_healthy_repo(tmp_path / "shadow", version="5.21.42")
    bin_dir = repo / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "fractalpus.bak").write_text("stub", encoding="utf-8")

    result = audit_repo_canary(repo, "5.21.42")
    assert result["ok"] is False
    assert result["shadow_free_ok"] is False
    assert "bin/fractalpus.bak" in result["shadow_binaries"]
    assert "scripts/helper.py" not in result["shadow_binaries"]
    assert any(f["code"] == "shadow_binary_detected" for f in result["findings"])


def test_nonexistent_repo_fails_closed(tmp_path: Path) -> None:
    missing_dir = tmp_path / "does-not-exist"
    result = audit_repo_canary(missing_dir, "5.21.42")
    assert result["ok"] is False
    assert result["repo_exists"] is False
    assert result["thresholds_ok"] is False
    assert result["lockfile_ok"] is False
    assert result["shadow_free_ok"] is False
    assert any(f["code"] == "repo_missing" for f in result["findings"])


def test_dry_run_leaves_repo_files_untouched(tmp_path: Path) -> None:
    repo = _seed_healthy_repo(tmp_path / "readonly", version="5.21.42")
    before = {
        p.relative_to(repo).as_posix(): p.read_bytes()
        for p in sorted(repo.rglob("*"))
        if p.is_file()
    }
    report = run_enrolled_fleet_canary(repos=[repo], target_version="5.21.42", dry_run=True)
    after = {
        p.relative_to(repo).as_posix(): p.read_bytes()
        for p in sorted(repo.rglob("*"))
        if p.is_file()
    }
    assert report["dry_run"] is True
    assert after == before


def test_cli_canary_mode_and_default_mode_integration(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = _build_parser()
    healthy = _seed_healthy_repo(tmp_path / "cli-ok", version="5.21.42")
    failing = _seed_healthy_repo(tmp_path / "cli-fail", version="5.19.0")

    args_ok = parser.parse_args(
        ["fleet-upgrade-verify", "--canary", "--repo", str(healthy), "--target-version", "5.21.42", "--json"]
    )
    assert cmd_fleet_upgrade_verify(args_ok) == 0
    payload_ok = json.loads(capsys.readouterr().out)
    assert payload_ok["ok"] is True
    assert payload_ok["dry_run"] is True

    args_fail = parser.parse_args(
        ["fleet-upgrade-verify", "--canary", "--repo", str(failing), "--target-version", "5.21.42", "--json"]
    )
    assert cmd_fleet_upgrade_verify(args_fail) == 1
    payload_fail = json.loads(capsys.readouterr().out)
    assert payload_fail["ok"] is False
    assert payload_fail["failed_count"] == 1

    args_default = parser.parse_args(
        ["fleet-upgrade-verify", "--repo", str(healthy), "--target-version", "5.21.42", "--skip-cli-probe"]
    )
    fake_report = {
        "ok": True,
        "target_version": "5.21.42",
        "converged_count": 1,
        "fleet_size": 1,
        "drifted_count": 0,
        "total_nul_files": 0,
        "total_script_import_warnings": 0,
        "repos": [{"repo": str(healthy), "ok": True, "wheel_version": "5.21.42", "nul_corrupted_files": []}],
    }
    with patch(
        "fractalpus.commands.fleet_upgrade_verify_cmd.verify_fleet_convergence",
        return_value=fake_report,
    ) as mock_verify:
        assert cmd_fleet_upgrade_verify(args_default) == 0
        mock_verify.assert_called_once()
