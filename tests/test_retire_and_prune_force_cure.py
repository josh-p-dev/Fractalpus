"""Real-git regression tests for #4698 worktree hygiene retire/prune force-cure.

Uses real temporary git repositories (``git init``, real commits, real
``git worktree add``) with zero mocking of git operations. Only the
``fractalpus bus retire`` subprocess call inside ``_fleet_retire_lane_and_prune``
is stubbed to return exit code 0 so the real git worktree removal logic runs.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.disk_worktree_watchdog import DiskWorktreeWatchdog
from fractalpus.smartscripts import fleet_ops


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed in {cwd} (rc={proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "src.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "src.py")
    _git(repo, "commit", "-m", "initial commit")


def _add_merged_worktree(repo: Path, wt_path: Path, branch: str) -> None:
    _git(repo, "worktree", "add", "-b", branch, str(wt_path), "main")
    (wt_path / f"{branch.replace('/', '_')}.txt").write_text("lane work\n", encoding="utf-8")
    _git(wt_path, "add", ".")
    _git(wt_path, "commit", "-m", f"commit on {branch}")
    _git(repo, "merge", "--no-ff", branch, "-m", f"merge {branch}")


def _stub_bus_retire_only(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Stub only ``python -m fractalpus bus retire ...``; run real git commands."""
    real_run_cmd = fleet_ops._run_cmd
    seen_bus_retire: list[list[str]] = []

    def _wrapped_run_cmd(cmd: list[str], cwd: Path, **kwargs: Any) -> tuple[int, str, str]:
        if "bus" in cmd and "retire" in cmd:
            seen_bus_retire.append(list(cmd))
            return 0, "retired", ""
        return real_run_cmd(cmd, cwd=cwd, **kwargs)

    monkeypatch.setattr(fleet_ops, "_run_cmd", _wrapped_run_cmd)
    return seen_bus_retire


def _write_ephemeral_artifacts(wt_path: Path) -> None:
    (wt_path / "DONE.json").write_text('{"status": "done"}\n', encoding="utf-8")
    ops_dir = wt_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "artifact.json").write_text('{"ok": true}\n', encoding="utf-8")


def test_case_a_retire_removes_merged_worktree_with_ephemeral_untracked_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    wt = repo / ".worktrees" / "lane_ephemeral"
    _add_merged_worktree(repo, wt, "lane/ephemeral")
    _write_ephemeral_artifacts(wt)

    seen_bus = _stub_bus_retire_only(monkeypatch)

    result = fleet_ops._fleet_retire_lane_and_prune(
        repo_root=str(repo),
        lane_id="conv-ephemeral-1",
        worktree_path=str(wt),
    )

    assert len(seen_bus) == 1
    assert result["exit_code"] == 0
    assert result["worktree_cleaned"] is True
    assert result["forced_ephemeral_cleanup"] is True
    assert not wt.exists()

    wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
    assert "lane_ephemeral" not in wt_list


def test_case_b1_retire_refuses_worktree_with_uncommitted_tracked_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    wt = repo / ".worktrees" / "lane_dirty_tracked"
    _add_merged_worktree(repo, wt, "lane/dirty-tracked")
    _write_ephemeral_artifacts(wt)
    edited_file = wt / "src.py"
    edited_file.write_text("VALUE = 2  # uncommitted edit\n", encoding="utf-8")

    _stub_bus_retire_only(monkeypatch)

    result = fleet_ops._fleet_retire_lane_and_prune(
        repo_root=str(repo),
        lane_id="conv-dirty-tracked-1",
        worktree_path=str(wt),
    )

    assert result["exit_code"] != 0
    assert result["worktree_cleaned"] is False
    assert result["reason"] == "uncommitted_tracked_changes"
    assert wt.exists()
    assert edited_file.read_text(encoding="utf-8") == "VALUE = 2  # uncommitted edit\n"


def test_case_b2_retire_refuses_worktree_with_unpushed_unmerged_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    wt = repo / ".worktrees" / "lane_unmerged"
    _git(repo, "worktree", "add", "-b", "lane/unmerged", str(wt), "main")
    (wt / "unmerged.py").write_text("UNMERGED = True\n", encoding="utf-8")
    _git(wt, "add", "unmerged.py")
    _git(wt, "commit", "-m", "unmerged commit")
    _write_ephemeral_artifacts(wt)

    _stub_bus_retire_only(monkeypatch)

    result = fleet_ops._fleet_retire_lane_and_prune(
        repo_root=str(repo),
        lane_id="conv-unmerged-1",
        worktree_path=str(wt),
    )

    assert result["exit_code"] != 0
    assert result["worktree_cleaned"] is False
    assert result["reason"] == "unpushed_commits"
    assert wt.exists()
    assert (wt / "unmerged.py").exists()


def test_case_c_watchdog_sweeps_ephemeral_orphan_and_preserves_active_and_dirty(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    orphan_wt = repo / ".worktrees" / "orphan_ephemeral"
    _add_merged_worktree(repo, orphan_wt, "lane/orphan-ephemeral")
    _write_ephemeral_artifacts(orphan_wt)

    active_wt = repo / ".worktrees" / "active_conv"
    _add_merged_worktree(repo, active_wt, "lane/active-conv")
    _write_ephemeral_artifacts(active_wt)

    dirty_wt = repo / ".worktrees" / "dirty_tracked"
    _add_merged_worktree(repo, dirty_wt, "lane/dirty-tracked")
    _write_ephemeral_artifacts(dirty_wt)
    (dirty_wt / "src.py").write_text("VALUE = 99  # dirty tracked\n", encoding="utf-8")

    watchdog = DiskWorktreeWatchdog(
        repo,
        active_worktree_paths=[active_wt],
        min_age_seconds=0.0,
    )
    receipt = watchdog.sweep()

    assert not orphan_wt.exists()
    assert any(Path(p).resolve() == orphan_wt.resolve() for p in receipt.removed_worktrees)

    assert active_wt.exists()
    assert dirty_wt.exists()
    assert (dirty_wt / "src.py").read_text(encoding="utf-8") == "VALUE = 99  # dirty tracked\n"

    wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
    assert "orphan_ephemeral" not in wt_list
    assert "active_conv" in wt_list
    assert "dirty_tracked" in wt_list
