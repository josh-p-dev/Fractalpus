"""Behavioral tests for shared scripts/_gate_cli.py and anti_theater_guard.py wiring."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from scripts import _gate_cli

_REPO_ROOT = Path(__file__).resolve().parent.parent
_GUARD_SCRIPT = _REPO_ROOT / "scripts" / "anti_theater_guard.py"


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def test_gate_cli_repo_and_format_aliases() -> None:
    parser = argparse.ArgumentParser()
    _gate_cli.add_common_gate_args(parser)

    ns_long = parser.parse_args(["--repo-root", "alpha", "--format", "json"])
    assert ns_long.repo_root == "alpha"
    assert _gate_cli.resolve_output_format(ns_long) == "json"

    ns_short = parser.parse_args(["--repo", "beta", "--json"])
    assert ns_short.repo_root == "beta"
    assert _gate_cli.resolve_output_format(ns_short) == "json"

    ns_default = parser.parse_args([])
    assert ns_default.repo_root == "."
    assert _gate_cli.resolve_output_format(ns_default) == "text"


def test_gate_cli_incremental_diff_args() -> None:
    parser = argparse.ArgumentParser()
    _gate_cli.add_incremental_diff_args(parser)

    ns = parser.parse_args(
        ["--changed-files", "a.py", "b.py", "--git-diff", "--base", "main"]
    )
    assert ns.changed_files == ["a.py", "b.py"]
    assert ns.git_diff is True
    assert ns.base == "main"


def test_resolve_changed_files_handles_git_diff_and_missing_base(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    base_file = scripts_dir / "base_mod.py"
    base_file.write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=tmp_path, check=True, capture_output=True)

    changed_file = scripts_dir / "changed_mod.py"
    changed_file.write_text("VALUE = 2\n", encoding="utf-8")

    resolved = _gate_cli.resolve_changed_files(
        tmp_path,
        changed_files=["scripts/explicit.py"],
        git_diff=True,
        base="HEAD",
        extensions=(".py",),
    )
    assert "scripts/changed_mod.py" in resolved
    assert "scripts/explicit.py" in resolved

    # Missing base should fall back safely instead of raising.
    fallback = _gate_cli.resolve_changed_files(
        tmp_path,
        git_diff=True,
        base="",
        extensions=(".py",),
    )
    assert "scripts/changed_mod.py" in fallback


def test_anti_theater_guard_cli_accepts_unified_aliases(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    clean_file = scripts_dir / "clean_sample.py"
    clean_file.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(_GUARD_SCRIPT),
            "--repo",
            str(tmp_path),
            "--json",
            "--strict",
            "--changed-files",
            "scripts/clean_sample.py",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["scoped"] is True
    assert payload["scanned_files"] == 1
    assert payload["finding_count"] == 0


def test_anti_theater_guard_cli_git_diff_scoping(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "base.py").write_text("X = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=tmp_path, check=True, capture_output=True)

    (scripts_dir / "added.py").write_text("Y = 2\n", encoding="utf-8")

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(_GUARD_SCRIPT),
            "--repo-root",
            str(tmp_path),
            "--format",
            "json",
            "--strict",
            "--git-diff",
            "--base",
            "HEAD",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["scoped"] is True
    assert payload["scanned_files"] == 1
    assert payload["finding_count"] == 0
