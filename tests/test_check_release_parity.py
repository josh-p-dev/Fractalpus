"""Tests for scripts/check_release_parity.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_release_parity.py"


def _write_fixture(repo: Path, version: str = "2.8.0", overrides: dict[str, str] | None = None) -> None:
    files = {
        "pyproject.toml": f'[project]\nname = "fractalpus"\nversion = "{version}"\n',
        "plugin.json": json.dumps({"name": "fractalpus", "version": version}, indent=2) + "\n",
        "README.md": (
            f'<img alt="Version: {version}" src="https://img.shields.io/badge/version-{version}-a855f7.svg" />\n'
            f"pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v{version}/fractalpus-{version}-py3-none-any.whl\n"
        ),
        "llms.txt": (
            f"# Fractalpus (`{version}`)\n\n"
            f"pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v{version}/fractalpus-{version}-py3-none-any.whl\n"
        ),
        "docs/AGENT-SETUP.md": (
            f"# Fractalpus (`v{version}`) — Setup\n\n"
            f"pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v{version}/fractalpus-{version}-py3-none-any.whl\n"
        ),
        "CHANGELOG.md": (
            "# Changelog\n\n"
            "## [Unreleased]\n\n"
            f"## [{version}] - 2026-12-21\n\n"
            "### Added\n- Something.\n"
        ),
    }
    if overrides:
        files.update(overrides)
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _run_cli(
    repo: Path,
    *extra_args: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    run_env = os.environ.copy() if env is not None else None
    if run_env is not None and env is not None:
        run_env.update(env)
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--repo-root", str(repo), *extra_args],
        capture_output=True,
        text=True,
        check=False,
        env=run_env,
    )


def test_all_matching_exits_zero(tmp_path: Path) -> None:
    _write_fixture(tmp_path, version="2.8.0")
    proc = _run_cli(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Status: ok" in proc.stdout
    assert "Exit code: 0" in proc.stdout


def test_mismatch_detected_across_files(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        version="2.8.0",
        overrides={
            "llms.txt": (
                "# Fractalpus (`2.2.0`)\n\n"
                "pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v2.2.0/fractalpus-2.2.0-py3-none-any.whl\n"
            ),
            "CHANGELOG.md": "## [Unreleased]\n\n## [2.7.0] - 2026-12-20\n",
        },
    )
    proc = _run_cli(tmp_path)
    assert proc.returncode == 1
    assert "Exit code: 1" in proc.stdout
    assert "llms.txt" in proc.stdout
    assert "2.2.0" in proc.stdout
    assert "CHANGELOG.md" in proc.stdout
    assert "2.7.0" in proc.stdout


def test_dry_run_flag_match_and_mismatch(tmp_path: Path) -> None:
    _write_fixture(tmp_path, version="2.8.0")
    ok_proc = _run_cli(tmp_path, "--dry-run")
    assert ok_proc.returncode == 0
    assert "[dry-run]" in ok_proc.stdout

    (tmp_path / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "2.7.9"}), encoding="utf-8")
    fail_proc = _run_cli(tmp_path, "--dry-run")
    assert fail_proc.returncode == 1
    assert "plugin.json" in fail_proc.stdout
    assert "2.7.9" in fail_proc.stdout


def test_expected_version_override(tmp_path: Path) -> None:
    _write_fixture(tmp_path, version="2.8.0")
    ok_proc = _run_cli(tmp_path, "--expected-version", "2.8.0")
    assert ok_proc.returncode == 0

    fail_proc = _run_cli(tmp_path, "--expected-version", "3.0.0")
    assert fail_proc.returncode == 1
    assert "3.0.0" in fail_proc.stdout
    assert "pyproject.toml" in fail_proc.stdout


def test_missing_optional_files_skipped_gracefully(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "2.8.0"\n', encoding="utf-8")
    (tmp_path / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "2.8.0"}), encoding="utf-8")
    proc = _run_cli(tmp_path, "--json")
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["status"] == "ok"
    assert data["expected_version"] == "2.8.0"
    assert set(data["missing_files"]) == {"README.md", "llms.txt", "docs/AGENT-SETUP.md", "CHANGELOG.md"}


def test_json_output_schema(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        version="2.8.0",
        overrides={
            "llms.txt": "# Fractalpus (`2.2.0`)\n",
        },
    )
    proc = _run_cli(tmp_path, "--json")
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert set(data.keys()) == {
        "status",
        "exit_code",
        "expected_version",
        "summary",
        "matches",
        "mismatches",
        "missing_files",
    }
    assert data["status"] == "mismatch"
    assert data["exit_code"] == proc.returncode == 1
    assert data["expected_version"] == "2.8.0"
    assert isinstance(data["matches"], list) and len(data["matches"]) > 0
    assert isinstance(data["mismatches"], list) and len(data["mismatches"]) == 1
    assert data["mismatches"][0]["file"] == "llms.txt"
    assert data["mismatches"][0]["found"] == "2.2.0"
    assert data["mismatches"][0]["expected"] == "2.8.0"
    assert isinstance(data["missing_files"], list)
    assert data["summary"] == {
        "total_checked": len(data["matches"]) + len(data["mismatches"]),
        "matches": len(data["matches"]),
        "mismatches": len(data["mismatches"]),
        "missing_files": len(data["missing_files"]),
        "exit_code": proc.returncode,
    }


def test_json_output_passing_fixture(tmp_path: Path) -> None:
    _write_fixture(tmp_path, version="2.8.0")
    proc = _run_cli(tmp_path, "--json")
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["status"] == "ok"
    assert data["exit_code"] == 0
    assert data["summary"]["mismatches"] == 0
    assert data["summary"]["matches"] == len(data["matches"])
    assert data["summary"]["missing_files"] == len(data["missing_files"])
    assert data["summary"]["total_checked"] == len(data["matches"])
    assert data["summary"]["exit_code"] == 0


def test_markdown_output_passing_fixture(tmp_path: Path) -> None:
    _write_fixture(tmp_path, version="2.8.0")
    proc = _run_cli(tmp_path, "--markdown")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "### Release Version Parity Check" in proc.stdout
    assert "**Status:** `ok`" in proc.stdout
    assert "**Exit code:** `0`" in proc.stdout
    assert "| Status | File | Line | Label | Found | Expected |" in proc.stdout
    assert "| OK | `pyproject.toml`" in proc.stdout
    assert "| FAIL |" not in proc.stdout


def test_markdown_output_mismatch_fixture(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        version="2.8.0",
        overrides={
            "llms.txt": "# Fractalpus (`2.2.0`)\n",
        },
    )
    proc = _run_cli(tmp_path, "--markdown")
    assert proc.returncode == 1
    assert "**Status:** `mismatch`" in proc.stdout
    assert "**Exit code:** `1`" in proc.stdout
    assert "| FAIL | `llms.txt`" in proc.stdout
    assert "`2.2.0`" in proc.stdout
    assert "`2.8.0`" in proc.stdout


def test_markdown_output_dry_run_and_missing_files(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "2.8.0"\n', encoding="utf-8")
    (tmp_path / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "2.8.0"}), encoding="utf-8")
    proc = _run_cli(tmp_path, "--markdown", "--dry-run")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "[dry-run]" in proc.stdout.splitlines()[0]
    assert "Missing optional files (4):" in proc.stdout
    for rel in ("README.md", "llms.txt", "docs/AGENT-SETUP.md", "CHANGELOG.md"):
        assert rel in proc.stdout


def test_step_summary_explicit_path_creates_dirs_and_appends(tmp_path: Path) -> None:
    _write_fixture(tmp_path, version="2.8.0")
    summary_file = tmp_path / "nested" / "dir" / "step_summary.md"

    first = _run_cli(tmp_path, "--step-summary", str(summary_file))
    assert first.returncode == 0, first.stdout + first.stderr
    assert summary_file.is_file()
    first_content = summary_file.read_text(encoding="utf-8")
    assert "### Release Version Parity Check" in first_content
    assert "**Status:** `ok`" in first_content
    assert "| OK | `pyproject.toml`" in first_content
    assert first_content.endswith("\n")

    second = _run_cli(tmp_path, "--step-summary", str(summary_file), "--dry-run")
    assert second.returncode == 0, second.stdout + second.stderr
    second_content = summary_file.read_text(encoding="utf-8")
    assert second_content.count("### Release Version Parity Check") == 2
    assert "### Release Version Parity Check [dry-run]" in second_content
    assert second_content.startswith(first_content)


def test_step_summary_uses_github_env_var(tmp_path: Path) -> None:
    _write_fixture(tmp_path, version="2.8.0")
    summary_file = tmp_path / "gh_summary.md"

    first = _run_cli(
        tmp_path,
        "--step-summary",
        env={"GITHUB_STEP_SUMMARY": str(summary_file)},
    )
    assert first.returncode == 0, first.stdout + first.stderr
    assert summary_file.is_file()
    first_content = summary_file.read_text(encoding="utf-8")
    assert "### Release Version Parity Check" in first_content
    assert "| Status | File | Line | Label | Found | Expected |" in first_content

    second = _run_cli(
        tmp_path,
        "--step-summary",
        env={"GITHUB_STEP_SUMMARY": str(summary_file)},
    )
    assert second.returncode == 0, second.stdout + second.stderr
    second_content = summary_file.read_text(encoding="utf-8")
    assert second_content.count("### Release Version Parity Check") == 2


def test_step_summary_unset_or_empty_is_noop(tmp_path: Path) -> None:
    _write_fixture(tmp_path, version="2.8.0")
    before = {p.relative_to(tmp_path) for p in tmp_path.rglob("*")}

    unset_env = os.environ.copy()
    unset_env.pop("GITHUB_STEP_SUMMARY", None)
    proc_unset = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--repo-root", str(tmp_path), "--step-summary"],
        capture_output=True,
        text=True,
        check=False,
        env=unset_env,
    )
    assert proc_unset.returncode == 0, proc_unset.stdout + proc_unset.stderr
    assert "Status: ok" in proc_unset.stdout

    proc_empty = _run_cli(tmp_path, "--step-summary", env={"GITHUB_STEP_SUMMARY": "   "})
    assert proc_empty.returncode == 0, proc_empty.stdout + proc_empty.stderr
    assert "Status: ok" in proc_empty.stdout

    after = {p.relative_to(tmp_path) for p in tmp_path.rglob("*")}
    assert after == before
