"""Tests for DG-2 worktree isolation guard and fast auditor path traversal."""
from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.auditor_cells.config_and_io import (
    _collect_python_target_files,
    _display_path,
)
from hooks.pre_tool_use_cells import worktree_isolation_guard
from scripts import anti_theater_guard


def _payload(command: str, cwd: Path, *, level: str = "L3", role: str = "builder") -> dict:
    return {
        "tool_name": "run_command",
        "tool_input": {"CommandLine": command},
        "cwd": str(cwd),
        "level": level,
        "role": role,
    }


def test_worktree_guard_blocks_branch_and_commit_in_primary_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "primary_repo"
    (repo / ".git").mkdir(parents=True)

    deny_branch = worktree_isolation_guard.evaluate(
        _payload("git checkout -b feat/x", repo)
    )
    assert deny_branch is not None

    deny_commit = worktree_isolation_guard.evaluate(
        _payload('git commit -m "x"', repo)
    )
    assert deny_commit is not None


def test_worktree_guard_allows_linked_worktree_worktree_ops_and_readonly(tmp_path: Path) -> None:
    linked = tmp_path / "linked_wt"
    linked.mkdir(parents=True)
    (linked / ".git").write_text("gitdir: ../primary/.git/worktrees/linked_wt\n", encoding="utf-8")

    assert worktree_isolation_guard.evaluate(_payload('git commit -m "x"', linked)) is None

    primary = tmp_path / "primary_repo"
    (primary / ".git").mkdir(parents=True)

    assert (
        worktree_isolation_guard.evaluate(
            _payload("git worktree add ../wt -b feat/y origin/main", primary)
        )
        is None
    )
    assert worktree_isolation_guard.evaluate(_payload("git worktree list", primary)) is None
    assert worktree_isolation_guard.evaluate(_payload("git status", primary)) is None
    assert worktree_isolation_guard.evaluate(_payload("git diff", primary)) is None


def test_anti_theater_and_auditor_skip_worktrees_build_and_dist(tmp_path: Path) -> None:
    scripts_dir = tmp_path / "scripts"
    real_file = scripts_dir / "bad.py"
    skipped_files = (
        tmp_path / ".worktrees" / "wt-1" / "bad.py",
        tmp_path / "worktrees" / "wt-2" / "bad.py",
        tmp_path / "build" / "lib" / "bad.py",
        tmp_path / "dist" / "bad.py",
        scripts_dir / ".worktrees" / "wt-1" / "bad.py",
        scripts_dir / "worktrees" / "wt-2" / "bad.py",
        scripts_dir / "build" / "lib" / "bad.py",
        scripts_dir / "dist" / "bad.py",
    )
    real_file.parent.mkdir(parents=True, exist_ok=True)
    real_file.write_text("x = 1\n", encoding="utf-8")
    for path in skipped_files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 2\n", encoding="utf-8")

    at_targets = anti_theater_guard._iter_target_files(tmp_path)
    assert at_targets == [real_file]

    py_targets = _collect_python_target_files(tmp_path, None)
    assert py_targets == [real_file]


def test_display_path_is_lexical_without_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail_resolve(self: Path, strict: bool = False) -> Path:
        raise AssertionError("Path.resolve must not be called by _display_path")

    monkeypatch.setattr(Path, "resolve", _fail_resolve)

    target = tmp_path / "scripts" / "tool.py"
    assert _display_path(target, tmp_path) == "scripts/tool.py"
