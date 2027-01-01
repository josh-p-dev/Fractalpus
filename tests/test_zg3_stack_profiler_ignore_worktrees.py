"""Tests that repo_profiler and stack_profiler ignore orphan worktree directories."""
from __future__ import annotations

import json
from pathlib import Path

from fractalpus.stack_profiler.detector import build_repo_snapshot
from fractalpus.stack_profiler.detector import profile_repo as detect_repo_profile
from scripts import repo_profiler

_ORPHAN_MARKERS = (
    ".worktrees",
    "worktrees",
    ".ops/worktrees",
    "feat-x",
    "l2_y",
)


def _make_repo_with_orphan_worktrees(tmp_path: Path) -> Path:
    repo = tmp_path / "sample-root"
    repo.mkdir()

    (repo / "pyproject.toml").write_text(
        '[build-system]\n'
        'requires = ["setuptools>=61"]\n'
        'build-backend = "setuptools.build_meta"\n\n'
        '[project]\n'
        'name = "sample-root"\n'
        'version = "0.1.0"\n'
        'dependencies = []\n\n'
        '[project.optional-dependencies]\n'
        'dev = ["pytest>=7"]\n',
        encoding="utf-8",
    )
    root_tests = repo / "tests"
    root_tests.mkdir()
    (root_tests / "test_root.py").write_text(
        "def test_ok() -> None:\n    assert True\n",
        encoding="utf-8",
    )

    orphan_dirs = (
        repo / ".worktrees" / "feat-x",
        repo / "worktrees" / "l2_y",
        repo / ".ops" / "worktrees" / "z",
    )
    for orphan in orphan_dirs:
        orphan.mkdir(parents=True)
        (orphan / "pyproject.toml").write_text(
            '[project]\nname = "orphan-pkg"\nversion = "0.0.1"\n',
            encoding="utf-8",
        )
        (orphan / "package.json").write_text(
            '{"name": "orphan-js", "version": "0.0.1"}\n',
            encoding="utf-8",
        )
        (orphan / "Cargo.toml").write_text(
            '[package]\nname = "orphan-rs"\nversion = "0.1.0"\nedition = "2021"\n',
            encoding="utf-8",
        )
        orphan_tests = orphan / "tests"
        orphan_tests.mkdir()
        (orphan_tests / "test_orphan.py").write_text(
            "def test_orphan() -> None:\n    assert True\n",
            encoding="utf-8",
        )

    return repo


def test_repo_profiler_ignores_orphan_worktrees(tmp_path: Path) -> None:
    repo = _make_repo_with_orphan_worktrees(tmp_path)
    profile = repo_profiler.profile_repo(repo)

    assert "python" in profile["languages"]
    assert profile["commands"]["test"]
    assert profile["monorepo"]["is_monorepo"] is False

    serialized = json.dumps(
        {
            "monorepo": profile["monorepo"],
            "packages": profile["packages"],
            "commands": profile["commands"],
            "pre_pr_verify": profile["pre_pr_verify"],
            "suggested_rules": profile["suggested_rules"],
        }
    )
    forbidden = (*_ORPHAN_MARKERS, "/z/", "pytest .worktrees", "pytest worktrees")
    for token in forbidden:
        assert token not in serialized, f"unexpected worktree token {token!r} in profile output"


def test_repo_profiler_cli_json_and_pre_pr_plan_ignore_orphan_worktrees(
    tmp_path: Path,
    capsys,
) -> None:
    repo = _make_repo_with_orphan_worktrees(tmp_path)

    rc_json = repo_profiler.main(["--repo", str(repo), "--json"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    payload = json.loads(out_json)
    assert "python" in payload["languages"]
    for token in _ORPHAN_MARKERS:
        assert token not in out_json, f"unexpected worktree token {token!r} in --json output"

    rc_plan = repo_profiler.main(["--repo", str(repo), "--pre-pr-plan"])
    out_plan = capsys.readouterr().out
    assert rc_plan == 0
    json.loads(out_plan)
    for token in _ORPHAN_MARKERS:
        assert token not in out_plan, f"unexpected worktree token {token!r} in --pre-pr-plan output"


def test_stack_profiler_detector_ignores_orphan_worktrees(tmp_path: Path) -> None:
    repo = _make_repo_with_orphan_worktrees(tmp_path)

    snapshot, _ = build_repo_snapshot(repo)
    for path_str in (*snapshot.rel_files, *snapshot.top_dirs):
        for token in _ORPHAN_MARKERS:
            assert token not in path_str, f"unexpected worktree token {token!r} in snapshot path {path_str!r}"

    report = detect_repo_profile(repo, emit_ledger=False)
    stack_ids = {s.stack_id for s in report.stacks}
    assert "python" in stack_ids

    data = report.to_dict()
    data.pop("repo_root", None)
    serialized = json.dumps(data)
    for token in _ORPHAN_MARKERS:
        assert token not in serialized, f"unexpected worktree token {token!r} in detector report"


def test_stack_profiler_detector_prunes_ops_worktrees_even_with_custom_skip_dirs(
    tmp_path: Path,
) -> None:
    repo = _make_repo_with_orphan_worktrees(tmp_path)
    snapshot, _ = build_repo_snapshot(repo, skip_dirs=frozenset())

    for rel_file in snapshot.rel_files:
        assert ".ops/worktrees" not in rel_file.replace("\\", "/")
