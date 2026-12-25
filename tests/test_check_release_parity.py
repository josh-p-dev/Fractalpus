"""Tests for scripts/check_release_parity.py."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_release_parity.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("check_release_parity", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_MODULE = _load_module()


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
) -> SimpleNamespace:
    argv = ["--repo-root", str(repo), *extra_args]
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    saved_env = os.environ.copy() if env is not None else None
    try:
        if env is not None:
            os.environ.update(env)
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            try:
                rc = _MODULE.main(argv)
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    finally:
        if saved_env is not None:
            os.environ.clear()
            os.environ.update(saved_env)
    return SimpleNamespace(
        returncode=int(rc),
        stdout=stdout_buf.getvalue(),
        stderr=stderr_buf.getvalue(),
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
    required_keys = {
        "status",
        "exit_code",
        "expected_version",
        "summary",
        "matches",
        "mismatches",
        "missing_files",
    }
    assert required_keys.issubset(data.keys())
    assert data["status"] == "mismatch"
    assert data["exit_code"] == proc.returncode == 1
    assert data["expected_version"] == "2.8.0"
    assert isinstance(data["matches"], list) and len(data["matches"]) > 0
    assert isinstance(data["mismatches"], list) and len(data["mismatches"]) == 1
    assert data["mismatches"][0]["file"] == "llms.txt"
    assert data["mismatches"][0]["found"] == "2.2.0"
    assert data["mismatches"][0]["expected"] == "2.8.0"
    assert isinstance(data["missing_files"], list)
    summary = data["summary"]
    assert summary["total_checked"] == len(data["matches"]) + len(data["mismatches"])
    assert summary["matches"] == len(data["matches"])
    assert summary["mismatches"] == len(data["mismatches"])
    assert summary["missing_files"] == len(data["missing_files"])
    assert summary["exit_code"] == proc.returncode


def test_readme_broken_relative_link_fails_parity(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs" / "VALID.md").write_text("# Valid\n", encoding="utf-8")
    _write_fixture(
        tmp_path,
        version="2.8.0",
        overrides={
            "README.md": (
                '<img alt="Version: 2.8.0" src="https://img.shields.io/badge/version-2.8.0-a855f7.svg" />\n'
                "[valid](docs/VALID.md)\n"
                "[broken](tests/does_not_exist.py)\n"
            ),
        },
    )
    proc = _run_cli(tmp_path, "--json")
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    broken = [m for m in data["mismatches"] if m["label"] == "readme.broken_relative_link"]
    assert len(broken) == 1
    assert broken[0]["found"] == "tests/does_not_exist.py"


def test_readme_valid_relative_link_passes_parity(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs" / "VALID.md").write_text("# Valid\n", encoding="utf-8")
    _write_fixture(
        tmp_path,
        version="2.8.0",
        overrides={
            "README.md": (
                '<img alt="Version: 2.8.0" src="https://img.shields.io/badge/version-2.8.0-a855f7.svg" />\n'
                "[valid](docs/VALID.md#section)\n"
                "[anchor](#local-heading)\n"
            ),
        },
    )
    proc = _run_cli(tmp_path, "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr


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


def test_hints_json_across_labels(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        version="2.8.0",
        overrides={
            "README.md": (
                '<img alt="Version: 2.8.0" src="https://img.shields.io/badge/version-2.8.0-a855f7.svg" />\n'
                "pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v2.7.0/fractalpus-2.6.0-py3-none-any.whl\n"
            ),
            "docs/AGENT-SETUP.md": (
                "# Fractalpus (`v2.8.0`) — Setup\n\n"
                "pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v3.0.0/fractalpus-3.0.0-py3-none-any.whl\n"
            ),
        },
    )
    proc = _run_cli(tmp_path, "--expected-version", "3.0.0", "--json")
    assert proc.returncode == 1
    data = json.loads(proc.stdout)

    assert data["matches"], "expected at least one match to verify absence of hint key"
    for item in data["matches"]:
        assert "hint" not in item

    mismatches = data["mismatches"]
    assert mismatches
    for item in mismatches:
        assert isinstance(item.get("hint"), str) and item["hint"].strip()

    by_key = {(m["file"], m["label"]): m["hint"] for m in mismatches}
    assert ("pyproject.toml", "project.version") in by_key
    assert ("plugin.json", "json.version") in by_key
    assert ("README.md", "badge") in by_key
    assert ("llms.txt", "wheel_url") in by_key
    assert ("README.md", "wheel_url.tag") in by_key
    assert ("README.md", "wheel_url.filename") in by_key
    assert ("llms.txt", "header") in by_key
    assert ("docs/AGENT-SETUP.md", "header") in by_key
    assert "v3.0.0" in by_key[("docs/AGENT-SETUP.md", "header")]
    assert "v prefix" in by_key[("docs/AGENT-SETUP.md", "header")].lower()
    assert ("CHANGELOG.md", "latest_release_heading") in by_key


def test_hints_json_parse_error(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        version="2.8.0",
        overrides={"plugin.json": "{not valid json\n"},
    )
    proc = _run_cli(tmp_path, "--json")
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    parse_errors = [m for m in data["mismatches"] if m["label"] == "json.parse_error"]
    assert len(parse_errors) == 1
    assert "Fix invalid JSON syntax in plugin.json" in parse_errors[0]["hint"]


def test_hints_human_and_markdown_output(tmp_path: Path) -> None:
    _write_fixture(
        tmp_path,
        version="2.8.0",
        overrides={"llms.txt": "# Fractalpus (`2.2.0`)\n"},
    )
    human_proc = _run_cli(tmp_path)
    assert human_proc.returncode == 1
    assert "Fix: " in human_proc.stdout
    assert "llms.txt" in human_proc.stdout

    md_proc = _run_cli(tmp_path, "--markdown")
    assert md_proc.returncode == 1
    assert "#### Remediation" in md_proc.stdout
    assert "- `llms.txt:" in md_proc.stdout


def test_clean_ok_has_no_hints(tmp_path: Path) -> None:
    _write_fixture(tmp_path, version="2.8.0")

    json_proc = _run_cli(tmp_path, "--json")
    assert json_proc.returncode == 0
    data = json.loads(json_proc.stdout)
    assert data["matches"]
    assert all("hint" not in m for m in data["matches"])

    human_proc = _run_cli(tmp_path)
    assert human_proc.returncode == 0
    assert "Fix:" not in human_proc.stdout

    md_proc = _run_cli(tmp_path, "--markdown")
    assert md_proc.returncode == 0
    assert "Remediation" not in md_proc.stdout


def test_strict_exit_clean_complete_fixture_exits_zero(tmp_path: Path) -> None:
    _write_fixture(tmp_path, version="2.8.0")
    proc = _run_cli(tmp_path, "--strict-exit", "--json")
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["status"] == "ok"
    assert data["exit_code"] == 0
    assert data["summary"]["exit_code"] == 0
    assert data["missing_files"] == []


def test_strict_exit_missing_optional_files_warns_and_exits_two(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "2.8.0"\n', encoding="utf-8")
    (tmp_path / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "2.8.0"}), encoding="utf-8")

    # Human output
    human_proc = _run_cli(tmp_path, "--strict-exit")
    assert human_proc.returncode == 2
    assert "Status: warning" in human_proc.stdout
    assert "Exit code: 2" in human_proc.stdout

    # JSON output
    json_proc = _run_cli(tmp_path, "--strict-exit", "--json")
    assert json_proc.returncode == 2
    data = json.loads(json_proc.stdout)
    assert data["status"] == "warning"
    assert data["exit_code"] == 2
    assert data["summary"]["exit_code"] == 2
    assert data["summary"]["mismatches"] == 0
    assert data["summary"]["missing_files"] == 4

    # Markdown output
    md_proc = _run_cli(tmp_path, "--strict-exit", "--markdown")
    assert md_proc.returncode == 2
    assert "**Status:** `warning`" in md_proc.stdout
    assert "**Exit code:** `2`" in md_proc.stdout


def test_default_without_strict_exit_missing_optional_files_exits_zero(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "2.8.0"\n', encoding="utf-8")
    (tmp_path / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "2.8.0"}), encoding="utf-8")

    proc = _run_cli(tmp_path, "--json")
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["status"] == "ok"
    assert data["exit_code"] == 0
    assert data["summary"]["exit_code"] == 0
    assert data["summary"]["missing_files"] == 4


def test_strict_exit_mismatch_with_missing_files_exits_one(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "2.8.0"\n', encoding="utf-8")
    (tmp_path / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "2.7.0"}), encoding="utf-8")

    proc = _run_cli(tmp_path, "--strict-exit", "--json")
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["status"] == "mismatch"
    assert data["exit_code"] == 1
    assert data["summary"]["exit_code"] == 1
    assert data["summary"]["mismatches"] == 1
    assert data["summary"]["missing_files"] == 4
