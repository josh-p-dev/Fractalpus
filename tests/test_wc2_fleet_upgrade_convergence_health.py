"""Behavioral tests for WC-2 (#7184): fleet upgrade convergence & multi-repo health snapshot."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from fractalpus.commands.fleet_upgrade_verify_cmd import cmd_fleet_upgrade_verify
from fractalpus.projects.multi_repo_health_snapshot import (
    collect_multi_repo_health_snapshot,
    format_multi_repo_health_snapshot,
    inspect_workspace_health,
)
from fractalpus.upgrade_cells.fleet_upgrade_convergence import (
    audit_repo_convergence,
    load_fleet_repos,
    normalize_version,
    verify_fleet_convergence,
)


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)


def _write_converged_state(repo_dir: Path, wheel_version: str, plugin_version: str | None = None) -> None:
    ops = repo_dir / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "auto_upgrade_state.json").write_text(
        json.dumps({"installed_version": wheel_version}),
        encoding="utf-8",
    )
    plugin_dir = repo_dir / ".fractalpus"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"version": plugin_version or wheel_version}),
        encoding="utf-8",
    )


def test_normalize_version_strips_prefix_and_whitespace() -> None:
    assert normalize_version("  v5.21.33 ") == "5.21.33"
    assert normalize_version("V5.21.33") == "5.21.33"
    assert normalize_version("5.21.33") == "5.21.33"


def test_load_fleet_repos_handles_malformed_and_missing_registry(tmp_path: Path) -> None:
    bad_reg = tmp_path / "bad_registry.json"
    bad_reg.write_text("{not valid json", encoding="utf-8")
    repo_a = tmp_path / "repo_a"
    repos = load_fleet_repos(repos=[repo_a, repo_a], registry_path=bad_reg)
    assert repos == [repo_a]

    missing_reg = tmp_path / "does_not_exist.json"
    assert load_fleet_repos(repos=[repo_a], registry_path=missing_reg) == [repo_a]


def test_audit_repo_convergence_handles_missing_repo_gracefully(tmp_path: Path) -> None:
    missing = tmp_path / "stale_missing_repo"
    report = audit_repo_convergence(missing, "v5.21.33")
    assert report["ok"] is False
    assert report["repo_exists"] is False
    assert report["version_drift"] is True
    assert report["plugin_manifest_drift"] is True
    assert report["cli_ok"] is False
    assert "verify_repo_path" in report["remediation_actions"]
    assert report["errors"]


def test_verify_fleet_convergence_detects_skew_and_nul_corruption(tmp_path: Path) -> None:
    good_repo = tmp_path / "good"
    skew_repo = tmp_path / "skew"
    nul_repo = tmp_path / "nul_corrupt"
    good_repo.mkdir()
    skew_repo.mkdir()
    nul_repo.mkdir()

    _write_converged_state(good_repo, "v5.21.33", "5.21.33")
    _write_converged_state(skew_repo, "5.21.30", "5.21.33")
    _write_converged_state(nul_repo, "5.21.33", "5.21.33")
    (nul_repo / ".ops" / "corrupt.json").write_bytes(b"ok\x00bad")

    fleet = verify_fleet_convergence(
        repos=[good_repo, skew_repo, nul_repo],
        target_version="5.21.33",
        skip_cli_probe=True,
    )
    assert fleet["ok"] is False
    assert fleet["fleet_size"] == 3
    assert fleet["converged_count"] == 1
    assert fleet["drifted_count"] == 2
    assert fleet["total_nul_files"] == 1

    by_name = {Path(item["repo"]).name: item for item in fleet["repos"]}
    assert by_name["good"]["ok"] is True
    assert by_name["skew"]["version_drift"] is True
    assert "upgrade_wheel" in by_name["skew"]["remediation_actions"]
    assert by_name["nul_corrupt"]["nul_corrupted_files"] == [".ops/corrupt.json"]


def test_fleet_upgrade_verify_cmd_outputs_json_and_summary(tmp_path: Path, capsys) -> None:
    good_repo = tmp_path / "good"
    good_repo.mkdir()
    _write_converged_state(good_repo, "5.21.33", "5.21.33")
    out_file = tmp_path / "receipt.json"

    args = argparse.Namespace(
        repo=[str(good_repo)],
        registry=None,
        target_version="v5.21.33",
        skip_cli_probe=True,
        json=False,
        output=str(out_file),
    )
    rc = cmd_fleet_upgrade_verify(args)
    assert rc == 0
    captured = capsys.readouterr()
    assert "PASS" in captured.out
    assert "target=5.21.33" in captured.out
    assert "converged=1/1" in captured.out

    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["ok"] is True
    assert saved["fleet_size"] == 1


def test_multi_repo_health_snapshot_normalizes_version_prefix_and_counts_skew(tmp_path: Path) -> None:
    aligned = tmp_path / "aligned"
    skewed = tmp_path / "skewed"
    missing = tmp_path / "missing"
    _init_git_repo(aligned)
    _init_git_repo(skewed)

    (aligned / ".ops").mkdir(parents=True, exist_ok=True)
    (aligned / ".ops" / "fractalpus.json").write_text(
        json.dumps({"fractalpus_version": "v5.21.33"}),
        encoding="utf-8",
    )
    (skewed / ".ops").mkdir(parents=True, exist_ok=True)
    (skewed / ".ops" / "fractalpus.json").write_text(
        json.dumps({"fractalpus_version": "5.21.30"}),
        encoding="utf-8",
    )

    aligned_health = inspect_workspace_health(aligned, expected_version="5.21.33")
    assert aligned_health["version_skew"] is False

    snapshot = collect_multi_repo_health_snapshot(
        [aligned, skewed, missing],
        expected_version="5.21.33",
    )
    summary = snapshot["summary"]
    assert summary["total_workspaces"] == 3
    assert summary["version_skew_count"] == 1
    assert summary["missing"] == 1

    rendered = format_multi_repo_health_snapshot(snapshot)
    assert "Multi-Repo Health:" in rendered
    assert "skew=5.21.30!=5.21.33" in rendered
