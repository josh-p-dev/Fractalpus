"""Behavioral tests for Release Train Hard Pre-Cut Gate."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path

import fractalpus.commands
from fractalpus.commands.release_precut_gate_cmd import (
    COMMAND_SPEC,
    main,
)
from fractalpus.release_train.precut_hard_gate import (
    PrecutHardGate,
    format_precut_gate_report,
    run_precut_hard_gate,
    scan_nul_canary,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_clean_repo(tmp_path: Path) -> Path:
    """Create a minimal valid repository fixture on disk."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)

    (repo / "pyproject.toml").write_text(
        '[project]\n'
        'name = "fractalpus"\n'
        'version = "1.2.3"\n\n'
        "[tool.setuptools.packages.find]\n"
        'include = ["fractalpus*"]\n',
        encoding="utf-8",
    )
    (repo / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "1.2.3"}, indent=2),
        encoding="utf-8",
    )

    pkg_dir = repo / "fractalpus"
    commands_dir = pkg_dir / "commands"
    commands_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text('"""Sample package."""\n', encoding="utf-8")
    (commands_dir / "__init__.py").write_text('"""Sample commands."""\n', encoding="utf-8")
    (commands_dir / "sample_cmd.py").write_text(
        '"""Clean sample command module."""\n\n'
        "from fractalpus.release_train.precut_hard_gate import SCHEMA_VERSION\n\n"
        "def get_schema() -> str:\n"
        "    return SCHEMA_VERSION\n",
        encoding="utf-8",
    )

    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "state.json").write_text(
        json.dumps({"status": "ok", "version": "1.2.3"}),
        encoding="utf-8",
    )
    return repo


def test_clean_repo_passes_all_subgates(tmp_path: Path) -> None:
    repo = _make_clean_repo(tmp_path)

    report = PrecutHardGate(repo, static_only=True).run()

    assert report.verdict == "pass"
    assert report.passed is True
    assert report.failed_checks == []
    assert report.remediation == []
    assert {
        "wheel_import_purity",
        "packaging_parity",
        "nul_byte_canary",
    } <= set(report.checks)
    for check in report.checks.values():
        assert check.passed is True
        assert check.status == "pass"

    rendered = format_precut_gate_report(report)
    assert "precut-hard-gate: PASS" in rendered

    canary = scan_nul_canary([repo])
    assert canary["corrupted_count"] == 0
    assert canary["corrupted_files"] == []


def test_wheel_import_purity_blocks_scripts_import(tmp_path: Path) -> None:
    repo = _make_clean_repo(tmp_path)
    (repo / "fractalpus" / "commands" / "bad_cmd.py").write_text(
        "from scripts.foo import bar\n",
        encoding="utf-8",
    )

    report = run_precut_hard_gate(repo, static_only=True)

    assert report.verdict == "block"
    assert report.passed is False
    assert "wheel_import_purity" in report.failed_checks
    assert any("wheel-purity" in step for step in report.remediation)


def test_packaging_parity_blocks_drift(tmp_path: Path) -> None:
    repo = _make_clean_repo(tmp_path)
    (repo / ".ops" / "fractalpus.lock.json").write_text(
        json.dumps({"version": "9.9.9", "files": {}}, indent=2),
        encoding="utf-8",
    )

    report = run_precut_hard_gate(repo, static_only=True)

    assert report.verdict == "block"
    assert report.passed is False
    assert "packaging_parity" in report.failed_checks
    assert any("packaging-parity" in step for step in report.remediation)


def test_nul_byte_canary_blocks_zero_filled_and_embedded_nul(tmp_path: Path) -> None:
    repo = _make_clean_repo(tmp_path)
    (repo / ".ops" / "corrupt.json").write_bytes(b"\x00" * 64)
    (repo / "config.json").write_bytes(b"abc\x00def")

    report = run_precut_hard_gate(repo, static_only=True)

    assert report.verdict == "block"
    assert report.passed is False
    assert "nul_byte_canary" in report.failed_checks
    assert any("doctor-repair-nul" in step for step in report.remediation)
    assert report.checks["nul_byte_canary"].details["corrupted_count"] >= 2


def test_fail_closed_on_missing_repo_root(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"

    report = run_precut_hard_gate(missing, static_only=True)

    assert report.verdict == "block"
    assert report.passed is False
    assert len(report.failed_checks) == 3


def test_cli_entrypoint_clean_and_dirty(tmp_path: Path, capsys) -> None:
    assert COMMAND_SPEC.name == "release-precut-gate"

    clean_repo = _make_clean_repo(tmp_path / "clean")
    clean_rc = main(
        [
            "check",
            "--repo-root",
            str(clean_repo),
            "--static-only",
            "--json",
            "--strict",
        ]
    )
    clean_out = json.loads(capsys.readouterr().out)
    assert clean_rc == 0
    assert clean_out["verdict"] == "pass"
    assert clean_out["passed"] is True

    # Live registry entrypoint invocation via fractalpus.commands
    fractalpus.commands.discover_commands()
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    fractalpus.commands.register_all_commands(subparsers)
    parsed = parser.parse_args(
        [
            "release-precut-gate",
            "check",
            "--repo-root",
            str(clean_repo),
            "--static-only",
            "--json",
            "--strict",
        ]
    )
    live_rc = parsed.func(parsed)
    live_out = json.loads(capsys.readouterr().out)
    assert live_rc == 0
    assert live_out["verdict"] == "pass"
    assert live_out["passed"] is True

    dirty_repo = _make_clean_repo(tmp_path / "dirty")
    (dirty_repo / "config.json").write_bytes(b"\x00" * 16)
    dirty_rc = main(
        [
            "check",
            "--repo-root",
            str(dirty_repo),
            "--static-only",
            "--json",
            "--strict",
        ]
    )
    dirty_out = json.loads(capsys.readouterr().out)
    assert dirty_rc == 1
    assert dirty_out["verdict"] == "block"
    assert dirty_out["passed"] is False


def test_owned_files_have_zero_scripts_imports() -> None:
    targets = (
        REPO_ROOT / "fractalpus" / "release_train" / "precut_hard_gate.py",
        REPO_ROOT / "fractalpus" / "commands" / "release_precut_gate_cmd.py",
        REPO_ROOT / "tests" / "test_release_precut_hard_gate.py",
    )
    violations: list[str] = []
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "scripts" or alias.name.startswith("scripts."):
                        violations.append(f"{path}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module == "scripts" or module.startswith("scripts."):
                    violations.append(f"{path}:{node.lineno}: from {module} import ...")

    assert violations == []
