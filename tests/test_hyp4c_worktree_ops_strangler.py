"""Behavioral tests for Strangler-Fig decomposition of fractalpus/worktree_ops.py (HYP-4C #9632)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fractalpus import worktree_ops
from fractalpus.bus_cells import worktree_ops_create, worktree_ops_prune

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_worktree_ops_facade_line_count_gate() -> None:
    facade_path = REPO_ROOT / "fractalpus" / "worktree_ops.py"
    lines = facade_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 1320, f"Expected <= 1320 LOC, got {len(lines)}"


def test_zero_circular_imports_in_fresh_subprocesses() -> None:
    for mod in (
        "fractalpus.bus_cells.worktree_ops_create",
        "fractalpus.bus_cells.worktree_ops_prune",
        "fractalpus.worktree_ops",
    ):
        proc = subprocess.run(
            [sys.executable, "-c", f"import {mod}"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Failed importing {mod}: {proc.stderr}"


def test_public_api_parity_with_cells() -> None:
    assert worktree_ops.resolve_canonical_worktree_root is worktree_ops_create.resolve_canonical_worktree_root
    assert worktree_ops.resolve_worktree_path is worktree_ops_create.resolve_worktree_path
    assert worktree_ops.classify_worktree_root_kind is worktree_ops_create.classify_worktree_root_kind
    assert worktree_ops.is_managed_worktree_path is worktree_ops_create.is_managed_worktree_path
    assert worktree_ops.guard_worktree_smartscripts_junction is worktree_ops_create.guard_worktree_smartscripts_junction
    assert worktree_ops.is_smartscripts_junction is worktree_ops_create.is_smartscripts_junction
    assert worktree_ops.gc_worktrees is worktree_ops_prune.gc_worktrees
    assert worktree_ops.worktree_gc is worktree_ops_prune.gc_worktrees
    assert worktree_ops.remove_worktree_safe is worktree_ops_prune.remove_worktree_safe
    assert worktree_ops.reap_merged_or_closed_worktrees is worktree_ops_prune.reap_merged_or_closed_worktrees
    assert worktree_ops.assess_worktree_disk_pressure is worktree_ops_prune.assess_worktree_disk_pressure
    assert worktree_ops.format_summary is worktree_ops_prune.format_summary
    for name in worktree_ops.__all__:
        assert hasattr(worktree_ops, name), f"Missing __all__ export: {name}"


def _git(args: list[str], cwd: Path) -> None:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"


def test_temp_git_repo_create_and_prune_roundtrip(tmp_path: Path) -> None:
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    origin.mkdir()
    repo.mkdir()

    _git(["init", "--bare", str(origin)], tmp_path)
    _git(["init", "-b", "main"], repo)
    _git(["config", "user.email", "test@example.com"], repo)
    _git(["config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(["add", "README.md"], repo)
    _git(["commit", "-m", "initial"], repo)
    _git(["remote", "add", "origin", str(origin)], repo)
    _git(["push", "-u", "origin", "main"], repo)

    wt_path = worktree_ops_create.resolve_worktree_path(repo, "wt-clean")
    assert worktree_ops.resolve_worktree_path(repo, "wt-clean") == wt_path
    assert worktree_ops_create.classify_worktree_root_kind(wt_path, repo) == "canonical"
    assert worktree_ops.is_managed_worktree_path(wt_path, repo) is True

    wt_path.parent.mkdir(parents=True, exist_ok=True)
    _git(["worktree", "add", "-b", "feat/clean-wt", str(wt_path), "main"], repo)

    # Dry-run via facade and direct cell match.
    facade_dry = worktree_ops.gc_worktrees(
        repo=repo,
        base_ref="origin/main",
        dry_run=True,
        stale_hours=0.0,
        skip_pid_probe=True,
    )
    cell_dry = worktree_ops_prune.gc_worktrees(
        repo=repo,
        base_ref="origin/main",
        dry_run=True,
        stale_hours=0.0,
        skip_pid_probe=True,
    )
    assert facade_dry["ok"] is True
    assert cell_dry["ok"] is True
    assert facade_dry["candidate_count"] == 1
    assert cell_dry["candidate_count"] == 1

    # Remove cleanly via direct cell.
    rm_res = worktree_ops_prune.remove_worktree_safe(
        wt_path,
        repo=repo,
        base_ref="origin/main",
        dry_run=False,
        prune=True,
        skip_pid_probe=True,
    )
    assert rm_res["ok"] is True
    assert rm_res["removed"] is True
    assert not wt_path.exists()
