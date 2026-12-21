"""Unit tests for scripts/repo_profiler.py --summary compact JSON output flag."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "repo_profiler.py"

EXPECTED_SUMMARY_KEYS: frozenset[str] = frozenset({
    "repo_name",
    "github_repo",
    "primary_stack",
    "languages_count",
    "frameworks_count",
    "package_managers_count",
    "is_monorepo",
    "docker_present",
    "ci_providers_count",
    "ci_workflows_count",
    "build_cmds_count",
    "test_cmds_count",
    "lint_cmds_count",
    "typecheck_cmds_count",
    "packages_count",
    "risk_globs_count",
})


def _make_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "sample-repo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (repo / "app.py").write_text("def hello() -> str:\n    return 'hi'\n", encoding="utf-8")
    return repo


def _run_profiler(repo: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--repo", str(repo), *extra_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_cli_summary_outputs_compact_single_line_json(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    result = _run_profiler(repo, "--summary")

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 1

    raw = lines[0]
    assert ", " not in raw
    assert ": " not in raw
    assert len(raw.encode("utf-8")) < 2048

    data = json.loads(raw)
    assert isinstance(data, dict)
    assert EXPECTED_SUMMARY_KEYS.issubset(data.keys())


def test_cli_summary_is_smaller_than_full_json(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    summary_res = _run_profiler(repo, "--summary")
    json_res = _run_profiler(repo, "--json")

    assert summary_res.returncode == 0, summary_res.stderr
    assert json_res.returncode == 0, json_res.stderr

    summary_bytes = len(summary_res.stdout.encode("utf-8"))
    full_bytes = len(json_res.stdout.encode("utf-8"))
    assert summary_bytes < full_bytes


def test_cli_default_and_json_outputs_preserved(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)

    default_res = _run_profiler(repo)
    assert default_res.returncode == 0, default_res.stderr
    assert "Repository Profile:" in default_res.stdout

    json_res = _run_profiler(repo, "--json")
    assert json_res.returncode == 0, json_res.stderr
    parsed = json.loads(json_res.stdout)
    assert isinstance(parsed, dict)
    assert len(json_res.stdout.splitlines()) > 1
