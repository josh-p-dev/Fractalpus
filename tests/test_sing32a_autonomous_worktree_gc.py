"""End-to-end real-git behavioral tests for SING-32A (#9879) autonomous worktree GC."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.autopilot.lease_aware_worktree_sweeper import (
    parse_worktree_porcelain,
    sweep_stale_and_locked_worktrees,
)
from fractalpus.bus_cells.worktree_ops_prune import reap_merged_or_closed_worktrees
from fractalpus.scale_ops.branch_and_worktree_gc import (
    WorktreeLeakCandidate,
    is_sniper_or_pool_worktree,
    plan_branch_and_worktree_gc,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "sing32a@example.com")
    _git(repo, "config", "user.name", "SING-32A Runner")
    (repo / "README.md").write_text("root\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _add_branch_worktree(
    repo: Path,
    wt_path: Path,
    branch: str,
    *,
    filename: str,
    merge_to_main: bool = True,
) -> None:
    _git(repo, "worktree", "add", "-b", branch, str(wt_path), "main")
    (wt_path / filename).write_text(f"{filename}\n", encoding="utf-8")
    _git(wt_path, "add", filename)
    _git(wt_path, "commit", "-m", f"add {filename}")
    if merge_to_main:
        _git(repo, "merge", "--no-ff", branch, "-m", f"merge {branch}")


def _list_worktree_paths(repo: Path) -> list[str]:
    out = _git(repo, "worktree", "list", "--porcelain").stdout
    return [_norm(rec.path) for rec in parse_worktree_porcelain(out)]


def _list_local_branches(repo: Path) -> set[str]:
    out = _git(repo, "branch", "--format=%(refname:short)").stdout
    return {line.strip() for line in out.splitlines() if line.strip()}


def _write_json(directory: Path, name: str, payload: dict[str, object]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_sweeper_reaps_merged_retired_detached_and_preserves_active_and_dirty(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    shifts_dir = repo / ".ops" / "shifts"
    now = datetime.now(timezone.utc)
    past_iso = (now - timedelta(hours=4)).isoformat().replace("+00:00", "Z")
    future_iso = (now + timedelta(hours=4)).isoformat().replace("+00:00", "Z")

    # 1. Active-leased sniper worktree (must be strictly preserved).
    wt_active = tmp_path / "wt-sniper-active"
    _add_branch_worktree(repo, wt_active, "sniper/active-1", filename="active.txt", merge_to_main=True)
    _git(repo, "worktree", "lock", "--reason", "live shift", str(wt_active))
    _write_json(
        shifts_dir,
        "active_sniper",
        {
            "worktree_path": str(wt_active),
            "branch": "sniper/active-1",
            "status": "active",
            "expires_at": future_iso,
        },
    )

    # 2. Merged & retired sniper worktree (expired lease, locked — must be unlocked, removed, branch deleted).
    wt_retired = tmp_path / "wt-sniper-retired"
    _add_branch_worktree(repo, wt_retired, "sniper/retired-1", filename="retired.txt", merge_to_main=True)
    _git(repo, "worktree", "lock", "--reason", "retired shift", str(wt_retired))
    _write_json(
        shifts_dir,
        "retired_sniper",
        {
            "worktree_path": str(wt_retired),
            "branch": "sniper/retired-1",
            "status": "retired",
            "expires_at": past_iso,
        },
    )

    # 3. Detached orphan sniper worktree merged into main (no lease — must be removed).
    wt_detached = tmp_path / "wt-sniper-detached-orphan"
    main_head = _git(repo, "rev-parse", "main").stdout.strip()
    _git(repo, "worktree", "add", "--detach", str(wt_detached), main_head)

    # 4. Dirty sniper worktree with uncommitted changes (must be strictly preserved).
    wt_dirty = tmp_path / "wt-sniper-dirty"
    _add_branch_worktree(repo, wt_dirty, "sniper/dirty-1", filename="dirty.txt", merge_to_main=True)
    (wt_dirty / "uncommitted.txt").write_text("do not delete\n", encoding="utf-8")

    # Sanity: all expected worktrees registered before GC (main + 4 sniper).
    expected_pre_gc = {
        _norm(repo),
        _norm(wt_active),
        _norm(wt_retired),
        _norm(wt_detached),
        _norm(wt_dirty),
    }
    assert set(_list_worktree_paths(repo)) == expected_pre_gc

    # Dry-run must make zero mutations.
    dry_receipt = sweep_stale_and_locked_worktrees(
        repo,
        base_ref="main",
        dry_run=True,
        bus_dirs=[shifts_dir],
    )
    assert dry_receipt.errors == []
    assert len(dry_receipt.planned_actions) == 2
    assert set(_list_worktree_paths(repo)) == expected_pre_gc
    assert "sniper/retired-1" in _list_local_branches(repo)

    # Execute sweep.
    receipt = sweep_stale_and_locked_worktrees(
        repo,
        base_ref="main",
        dry_run=False,
        bus_dirs=[shifts_dir],
    )
    assert receipt.errors == []
    assert receipt.pruned_metadata is True
    assert _norm(wt_retired) in {_norm(p) for p in receipt.unlocked_worktrees}
    assert {_norm(wt_retired), _norm(wt_detached)} == {_norm(p) for p in receipt.removed_worktrees}
    assert receipt.deleted_branches == ["sniper/retired-1"]

    # Real git state reflects exact expected post-GC count: main + active + dirty = 3.
    remaining_wts = set(_list_worktree_paths(repo))
    assert remaining_wts == {_norm(repo), _norm(wt_active), _norm(wt_dirty)}
    assert not wt_retired.exists()
    assert not wt_detached.exists()
    assert wt_active.exists()
    assert wt_dirty.exists()

    # Merged retired branch pruned; active, dirty, and main branches preserved.
    branches = _list_local_branches(repo)
    assert "sniper/retired-1" not in branches
    assert {"main", "sniper/active-1", "sniper/dirty-1"} <= branches


def test_reap_merged_or_closed_worktrees_prunes_branches_and_detached_orphans(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    shifts_dir = repo / ".ops" / "shifts"

    # Active shift-bound sniper worktree (protected).
    wt_active = tmp_path / "wt-sniper-live"
    _add_branch_worktree(repo, wt_active, "sniper/live-2", filename="live.txt", merge_to_main=True)
    _write_json(
        shifts_dir,
        "live_shift",
        {"worktree_path": str(wt_active), "branch": "sniper/live-2", "status": "active"},
    )

    # Merged sniper worktree with no active lease (should be removed + branch deleted).
    wt_merged = tmp_path / "wt-sniper-merged"
    _add_branch_worktree(repo, wt_merged, "sniper/merged-2", filename="merged.txt", merge_to_main=True)

    # Detached orphan sniper worktree at a commit merged into main (should be removed).
    wt_detached = tmp_path / "wt-sniper-orphan-det"
    main_head = _git(repo, "rev-parse", "main").stdout.strip()
    _git(repo, "worktree", "add", "--detach", str(wt_detached), main_head)

    # Dirty sniper worktree (protected).
    wt_dirty = tmp_path / "wt-sniper-dirty-2"
    _add_branch_worktree(repo, wt_dirty, "sniper/dirty-2", filename="dirty2.txt", merge_to_main=True)
    (wt_dirty / "wip.txt").write_text("uncommitted\n", encoding="utf-8")

    expected_pre_gc = {
        _norm(repo),
        _norm(wt_active),
        _norm(wt_merged),
        _norm(wt_detached),
        _norm(wt_dirty),
    }
    assert set(_list_worktree_paths(repo)) == expected_pre_gc

    res = reap_merged_or_closed_worktrees(
        repo,
        base_ref="main",
        apply=True,
        stale_hours=0.0,
        shifts_dirs=[shifts_dir],
        skip_pid_probe=True,
    )
    assert res["ok"] is True
    assert res["errors"] == []
    assert res["pruned"] is True
    assert {_norm(wt_merged), _norm(wt_detached)} == {_norm(p) for p in res["removed"]}
    assert res["pruned_branches"] == ["sniper/merged-2"]

    remaining_wts = set(_list_worktree_paths(repo))
    assert remaining_wts == {_norm(repo), _norm(wt_active), _norm(wt_dirty)}
    branches = _list_local_branches(repo)
    assert "sniper/merged-2" not in branches
    assert {"main", "sniper/live-2", "sniper/dirty-2"} <= branches


def test_sweeper_handles_cherry_picked_squash_merged_branch(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt = tmp_path / "wt-sniper-squash"
    _git(repo, "worktree", "add", "-b", "sniper/squash-1", str(wt), "main")
    (wt / "sq.txt").write_text("patch content\n", encoding="utf-8")
    _git(wt, "add", "sq.txt")
    _git(wt, "commit", "-m", "squash candidate")
    sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
    # Advance main so the cherry-pick/squash is guaranteed to be a non-ancestor commit
    # even when both commits happen within the same second.
    (repo / "main_advance.txt").write_text("unrelated main commit\n", encoding="utf-8")
    _git(repo, "add", "main_advance.txt")
    _git(repo, "commit", "-m", "advance main")
    _git(repo, "cherry-pick", "--no-commit", sha)
    _git(repo, "commit", "-m", "squash merge sniper/squash-1")

    # Disable branch delete check for cherry-picked commit (git branch -d refuses non-ancestors).
    receipt = sweep_stale_and_locked_worktrees(
        repo,
        base_ref="main",
        dry_run=False,
        prune_merged_branches=True,
    )
    assert receipt.errors == []
    assert _norm(wt) in {_norm(p) for p in receipt.removed_worktrees}
    assert not wt.exists()
    # Safe git branch -d refused non-ancestor delete and recorded a warning (never used -D).
    assert "sniper/squash-1" in _list_local_branches(repo)
    assert any(w.startswith("branch_delete_skipped:sniper/squash-1:") for w in receipt.warnings)


def test_planner_helpers_and_no_destructive_commands() -> None:
    assert is_sniper_or_pool_worktree("D:/Fractalpus-wt-sniper-sing32a-9879", "") is True
    assert is_sniper_or_pool_worktree("D:/repo/wt-pool-01", "") is True
    assert is_sniper_or_pool_worktree("D:/repo/wt-other", "sniper/fix-1") is True
    assert is_sniper_or_pool_worktree("D:/repo/wt-feature", "feat/normal") is False

    plan = plan_branch_and_worktree_gc(
        [
            WorktreeLeakCandidate(
                branch="sniper/ret-1",
                path="wt/sniper-ret-1",
                is_merged=True,
                is_retired=True,
            ),
            WorktreeLeakCandidate(
                branch="",
                path="wt/sniper-det-1",
                is_merged=True,
                is_detached=True,
            ),
        ]
    )
    assert plan.removed_worktree_paths == ("wt/sniper-ret-1", "wt/sniper-det-1")
    assert plan.deleted_branches == ("sniper/ret-1",)
    for cmd in plan.all_commands:
        assert cmd[0] == "git"
        assert "-D" not in cmd
        assert "-rf" not in cmd
