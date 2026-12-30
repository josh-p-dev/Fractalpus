"""Tests for downstream multi-repo fleet self-upgrade convergence verification."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus import commands
from fractalpus.cli import main
from fractalpus.upgrade_cells.fleet_upgrade_convergence import (
    SCHEMA_VERSION,
    verify_fleet_convergence,
)


def _create_repo(
    base_dir: Path,
    name: str,
    *,
    wheel_version: str | None = "2.4.0",
    plugin_version: str | None = "2.4.0",
) -> Path:
    repo = base_dir / name
    ops_dir = repo / ".ops"
    plugin_dir = repo / ".fractalpus"
    ops_dir.mkdir(parents=True, exist_ok=True)
    plugin_dir.mkdir(parents=True, exist_ok=True)

    if wheel_version is not None:
        (ops_dir / "auto_upgrade_state.json").write_text(
            json.dumps({"installed_version": wheel_version}),
            encoding="utf-8",
        )
    if plugin_version is not None:
        (plugin_dir / "plugin.json").write_text(
            json.dumps({"version": plugin_version}),
            encoding="utf-8",
        )
    return repo


def _clean_cli_runner(_repo: Path) -> tuple[int, str, str]:
    return (0, "fractalpus 2.4.0\n", "")


def test_happy_path_all_repos_converged(tmp_path: Path) -> None:
    repos = [
        _create_repo(tmp_path, "repo-alpha"),
        _create_repo(tmp_path, "repo-beta"),
        _create_repo(tmp_path, "repo-gamma"),
    ]

    report = verify_fleet_convergence(
        repos=repos,
        target_version="v2.4.0",
        cli_runner=_clean_cli_runner,
    )

    assert report["schema_version"] == SCHEMA_VERSION
    assert report["ok"] is True
    assert report["target_version"] == "2.4.0"
    assert report["fleet_size"] == 3
    assert report["converged_count"] == 3
    assert report["drifted_count"] == 0
    assert report["total_nul_files"] == 0
    assert report["total_script_import_warnings"] == 0
    assert len(report["repos"]) == 3
    for entry in report["repos"]:
        assert entry["ok"] is True
        assert entry["remediation_status"] == "converged"
        assert entry["version_drift"] is False
        assert entry["plugin_manifest_drift"] is False
        assert entry["cli_ok"] is True
        assert entry["nul_corrupted_files"] == []
        assert entry["script_import_warnings"] == []


def test_version_drift_detection(tmp_path: Path) -> None:
    repo_ok_1 = _create_repo(tmp_path, "repo-one")
    repo_drifted = _create_repo(tmp_path, "repo-two", wheel_version="2.3.0")
    repo_ok_2 = _create_repo(tmp_path, "repo-three")

    report = verify_fleet_convergence(
        repos=[repo_ok_1, repo_drifted, repo_ok_2],
        target_version="v2.4.0",
        cli_runner=_clean_cli_runner,
    )

    assert report["ok"] is False
    assert report["drifted_count"] >= 1

    by_repo = {Path(item["repo"]): item for item in report["repos"]}
    drifted = by_repo[repo_drifted]
    assert drifted["version_drift"] is True
    assert drifted["remediation_status"] == "remediation_required"
    assert "upgrade_wheel" in drifted["remediation_actions"]


def test_plugin_manifest_drift_detection(tmp_path: Path) -> None:
    repo_ok = _create_repo(tmp_path, "repo-ok")
    repo_manifest_drift = _create_repo(
        tmp_path, "repo-manifest", plugin_version="2.2.0"
    )
    repo_ok_2 = _create_repo(tmp_path, "repo-ok-2")

    report = verify_fleet_convergence(
        repos=[repo_ok, repo_manifest_drift, repo_ok_2],
        target_version="v2.4.0",
        cli_runner=_clean_cli_runner,
    )

    assert report["ok"] is False
    by_repo = {Path(item["repo"]): item for item in report["repos"]}
    drifted = by_repo[repo_manifest_drift]
    assert drifted["plugin_manifest_drift"] is True
    assert "sync_plugin_manifest" in drifted["remediation_actions"]


def test_nul_byte_state_corruption_detection(tmp_path: Path) -> None:
    repo_ok_1 = _create_repo(tmp_path, "repo-clean-1")
    repo_corrupt = _create_repo(tmp_path, "repo-corrupt")
    repo_ok_2 = _create_repo(tmp_path, "repo-clean-2")
    (repo_corrupt / ".ops" / "corrupt_state.json").write_bytes(
        b'{"ok": true}\x00\x00'
    )

    report = verify_fleet_convergence(
        repos=[repo_ok_1, repo_corrupt, repo_ok_2],
        target_version="v2.4.0",
        cli_runner=_clean_cli_runner,
    )

    assert report["ok"] is False
    assert report["total_nul_files"] >= 1

    by_repo = {Path(item["repo"]): item for item in report["repos"]}
    corrupt = by_repo[repo_corrupt]
    assert ".ops/corrupt_state.json" in corrupt["nul_corrupted_files"]
    assert "heal_nul_state" in corrupt["remediation_actions"]


def test_script_import_warning_detection(tmp_path: Path) -> None:
    repo_a = _create_repo(tmp_path, "repo-a")
    repo_b = _create_repo(tmp_path, "repo-b")
    repo_c = _create_repo(tmp_path, "repo-c")

    def warning_runner(repo: Path) -> tuple[int, str, str]:
        if repo == repo_b:
            return (
                0,
                "fractalpus 2.4.0\n",
                "DeprecationWarning: from scripts.legacy_helper import foo\n",
            )
        return (0, "fractalpus 2.4.0\n", "")

    report = verify_fleet_convergence(
        repos=[repo_a, repo_b, repo_c],
        target_version="v2.4.0",
        cli_runner=warning_runner,
    )

    assert report["ok"] is False
    assert report["total_script_import_warnings"] >= 1

    by_repo = {Path(item["repo"]): item for item in report["repos"]}
    flagged = by_repo[repo_b]
    assert any("scripts.legacy_helper" in w for w in flagged["script_import_warnings"])
    assert "fix_cli_import_warning" in flagged["remediation_actions"]


def test_registry_json_loading(tmp_path: Path) -> None:
    repos = [
        _create_repo(tmp_path, "reg-one"),
        _create_repo(tmp_path, "reg-two"),
        _create_repo(tmp_path, "reg-three"),
    ]
    registry_file = tmp_path / "fleet_registry.json"
    registry_file.write_text(
        json.dumps({"repos": [{"path": str(repo)} for repo in repos]}),
        encoding="utf-8",
    )

    report = verify_fleet_convergence(
        target_version="v2.4.0",
        registry_path=registry_file,
        cli_runner=_clean_cli_runner,
    )

    assert report["ok"] is True
    assert report["fleet_size"] == 3
    assert report["converged_count"] == 3


def test_cli_fleet_upgrade_verify_entrypoint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    converged_repos = [
        _create_repo(tmp_path, "cli-one"),
        _create_repo(tmp_path, "cli-two"),
        _create_repo(tmp_path, "cli-three"),
    ]
    output_ok = tmp_path / "reports" / "converged.json"
    argv_ok = ["fleet-upgrade-verify"]
    for repo in converged_repos:
        argv_ok.extend(["--repo", str(repo)])
    argv_ok.extend(
        [
            "--target-version",
            "v2.4.0",
            "--skip-cli-probe",
            "--json",
            "--output",
            str(output_ok),
        ]
    )

    exit_ok = main(argv_ok)
    captured_ok = capsys.readouterr()

    assert exit_ok == 0
    stdout_payload = json.loads(captured_ok.out)
    assert stdout_payload["ok"] is True
    assert stdout_payload["fleet_size"] == 3
    assert output_ok.is_file()
    file_payload = json.loads(output_ok.read_text(encoding="utf-8"))
    assert file_payload["ok"] is True
    assert file_payload["converged_count"] == 3

    drifted_repo = _create_repo(tmp_path, "cli-drifted", wheel_version="2.1.0")
    output_fail = tmp_path / "reports" / "drifted.json"
    exit_fail = main(
        [
            "fleet-upgrade-verify",
            "--repo",
            str(converged_repos[0]),
            "--repo",
            str(drifted_repo),
            "--target-version",
            "v2.4.0",
            "--skip-cli-probe",
            "--json",
            "--output",
            str(output_fail),
        ]
    )
    captured_fail = capsys.readouterr()

    assert exit_fail == 1
    fail_payload = json.loads(captured_fail.out)
    assert fail_payload["ok"] is False
    assert fail_payload["drifted_count"] >= 1
    assert output_fail.is_file()


def test_commands_discovery_registers_and_runs_fleet_upgrade_verify(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    discovered = commands.discover_commands()
    assert "fleet-upgrade-verify" in discovered

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    commands.register_all_commands(subparsers)

    repo = _create_repo(tmp_path, "discovered-repo")
    args = parser.parse_args(
        [
            "fleet-upgrade-verify",
            "--repo",
            str(repo),
            "--target-version",
            "v2.4.0",
            "--skip-cli-probe",
            "--json",
        ]
    )

    rc = args.func(args)
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["fleet_size"] == 1
    assert payload["converged_count"] == 1
