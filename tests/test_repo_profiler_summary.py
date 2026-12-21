"""Unit tests for repo_profiler.py --summary compact output flag."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

_HELPER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
_HELPER_SPEC = importlib.util.spec_from_file_location("_sibling_loader", _HELPER_PATH)
assert _HELPER_SPEC is not None and _HELPER_SPEC.loader is not None
_HELPER_MOD = sys.modules.get("_sibling_loader")
if _HELPER_MOD is None:
    _HELPER_MOD = importlib.util.module_from_spec(_HELPER_SPEC)
    sys.modules["_sibling_loader"] = _HELPER_MOD
    _HELPER_SPEC.loader.exec_module(_HELPER_MOD)

repo_profiler = _HELPER_MOD.load_sibling_module("repo_profiler")


EXPECTED_SUMMARY_KEYS = {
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
}


def _make_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample-repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "sample-repo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (repo / "main.py").write_text("print('hello')\n", encoding="utf-8")
    return repo


def test_summary_emits_compact_single_line_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_sample_repo(tmp_path)
    rc = repo_profiler.main(["--repo", str(repo), "--summary"])
    assert rc == 0

    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 1
    raw = lines[0]
    assert len(raw.encode("utf-8")) < 2048

    data = json.loads(raw)
    assert isinstance(data, dict)
    assert EXPECTED_SUMMARY_KEYS.issubset(data.keys())
    assert data["repo_name"] == "sample-repo"
    assert data["languages_count"] >= 1


def test_summary_uses_deterministic_sorted_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_sample_repo(tmp_path)
    rc = repo_profiler.main(["--repo", str(repo), "--summary"])
    assert rc == 0

    raw = capsys.readouterr().out.strip()
    data = json.loads(raw)
    assert list(data.keys()) == sorted(data.keys())


def test_summary_truncates_oversized_payload(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_sample_repo(tmp_path)
    huge_name = "x" * 5000
    fake_profile = repo_profiler.profile_repo(repo)
    fake_profile["repo_name"] = huge_name
    fake_profile["primary_stack"] = "y" * 5000

    with mock.patch.object(repo_profiler, "profile_repo", return_value=fake_profile):
        rc = repo_profiler.main(["--repo", str(repo), "--summary"])
    assert rc == 0

    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 1
    raw = lines[0]
    assert len(raw.encode("utf-8")) < 2048

    data = json.loads(raw)
    assert data.get("truncated") is True


def test_default_human_output_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_sample_repo(tmp_path)
    rc = repo_profiler.main(["--repo", str(repo)])
    assert rc == 0

    out = capsys.readouterr().out
    assert "Repository Profile: sample-repo" in out
    assert "primary_stack" in out


def test_json_output_unchanged_without_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_sample_repo(tmp_path)
    rc = repo_profiler.main(["--repo", str(repo), "--json"])
    assert rc == 0

    out = capsys.readouterr().out
    assert len(out.splitlines()) > 1
    data = json.loads(out)
    for key in ("languages", "commands", "monorepo", "docker", "ci"):
        assert key in data
