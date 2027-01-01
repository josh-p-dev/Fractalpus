"""Behavioral tests for FJ-2 safe branch and worktree GC planner."""

from __future__ import annotations

import inspect
import math
from datetime import datetime, timezone

from fractalpus.scale_ops import branch_and_worktree_gc
from fractalpus.scale_ops.branch_and_worktree_gc import (
    BranchGCPlan,
    WorktreeLeakCandidate,
    plan_branch_and_worktree_gc,
)
from fractalpus.scale_ops.worktree_volume_balancer import (
    VolumeSnapshot,
    WorktreeEntry,
    plan_disk_floor_reclaim,
    plan_volume_and_branch_gc,
)


def _assert_commands_safe(plan: BranchGCPlan) -> None:
    forbidden = {"rm", "rmtree", "-rf", "-D"}
    for cmd in plan.all_commands:
        assert cmd[0] == "git"
        assert cmd[:3] in (["git", "worktree", "remove"], ["git", "branch", "-d"])
        assert not (set(cmd) & forbidden)


def test_merged_clean_worktree_and_branch_ordering() -> None:
    candidates = [
        WorktreeLeakCandidate(
            branch="feat/merged-one",
            path="wt/merged-one",
            is_merged=True,
            estimated_mb=125.5,
        ),
        WorktreeLeakCandidate(
            branch="feat/merged-two",
            path="wt/merged-two",
            is_merged=True,
            estimated_mb=74.5,
        ),
    ]
    plan = plan_branch_and_worktree_gc(candidates)

    assert plan.removed_worktree_paths == ("wt/merged-one", "wt/merged-two")
    assert plan.deleted_branches == ("feat/merged-one", "feat/merged-two")
    assert plan.remove_worktree_commands == (
        ["git", "worktree", "remove", "wt/merged-one"],
        ["git", "worktree", "remove", "wt/merged-two"],
    )
    assert plan.delete_branch_commands == (
        ["git", "branch", "-d", "feat/merged-one"],
        ["git", "branch", "-d", "feat/merged-two"],
    )
    assert plan.all_commands == (
        ["git", "worktree", "remove", "wt/merged-one"],
        ["git", "worktree", "remove", "wt/merged-two"],
        ["git", "branch", "-d", "feat/merged-one"],
        ["git", "branch", "-d", "feat/merged-two"],
    )
    assert plan.estimated_reclaim_mb == 200.0
    _assert_commands_safe(plan)


def test_protected_branches_main_master_and_custom() -> None:
    candidates = [
        WorktreeLeakCandidate(branch="main", path="wt/main", is_merged=True),
        WorktreeLeakCandidate(branch="master", path="wt/master", is_merged=True),
        WorktreeLeakCandidate(branch="release/v1", path="wt/rel", is_merged=True),
        WorktreeLeakCandidate(branch="feat/ok", path="wt/ok", is_merged=True),
    ]
    plan = plan_branch_and_worktree_gc(
        candidates,
        protected_branches=("release/v1",),
    )

    assert plan.deleted_branches == ("feat/ok",)
    protected_targets = {target for target, _ in plan.protected_reasons}
    assert {"main", "master", "release/v1"} <= protected_targets
    _assert_commands_safe(plan)


def test_dirty_and_active_worktrees_protect_attached_branches() -> None:
    candidates = [
        WorktreeLeakCandidate(
            branch="feat/dirty",
            path="wt/dirty",
            is_merged=True,
            is_dirty=True,
        ),
        WorktreeLeakCandidate(
            branch="feat/active",
            path="wt/active",
            is_merged=True,
            is_active=True,
        ),
    ]
    plan = plan_branch_and_worktree_gc(candidates)

    assert plan.removed_worktree_paths == ()
    assert plan.deleted_branches == ()
    assert plan.all_commands == ()
    protected_targets = {target for target, _ in plan.protected_reasons}
    assert {"wt/dirty", "feat/dirty", "wt/active", "feat/active"} <= protected_targets


def test_unmerged_branch_and_worktree_protected_without_force_delete() -> None:
    candidates = [
        WorktreeLeakCandidate(
            branch="feat/unmerged",
            path="wt/unmerged",
            is_merged=False,
            estimated_mb=50.0,
        ),
    ]
    plan = plan_branch_and_worktree_gc(candidates)

    assert plan.all_commands == ()
    assert plan.estimated_reclaim_mb == 0.0
    assert any("unmerged" in reason for _, reason in plan.protected_reasons)
    _assert_commands_safe(plan)


def test_detached_head_and_blank_branch_remove_clean_merged_worktree_only() -> None:
    candidates = [
        WorktreeLeakCandidate(
            branch="HEAD",
            path="wt/detached",
            is_merged=True,
            is_detached=True,
            estimated_mb=10.0,
        ),
        WorktreeLeakCandidate(
            branch="   ",
            path="wt/blank",
            is_merged=True,
            estimated_mb=20.0,
        ),
    ]
    plan = plan_branch_and_worktree_gc(candidates)

    assert plan.removed_worktree_paths == ("wt/detached", "wt/blank")
    assert plan.deleted_branches == ()
    assert plan.estimated_reclaim_mb == 30.0
    _assert_commands_safe(plan)


def test_deduplication_and_non_finite_or_negative_mb_clamped() -> None:
    candidates = [
        WorktreeLeakCandidate(
            branch="feat/dup",
            path="wt/dup",
            is_merged=True,
            estimated_mb=math.nan,
        ),
        WorktreeLeakCandidate(
            branch="feat/dup",
            path="wt/dup",
            is_merged=True,
            estimated_mb=math.inf,
        ),
        WorktreeLeakCandidate(
            branch="feat/neg",
            path="wt/neg",
            is_merged=True,
            estimated_mb=-42.0,
        ),
    ]
    plan = plan_branch_and_worktree_gc(candidates)

    assert plan.removed_worktree_paths == ("wt/dup", "wt/neg")
    assert plan.deleted_branches == ("feat/dup", "feat/neg")
    assert plan.estimated_reclaim_mb == 0.0
    _assert_commands_safe(plan)


def test_min_idle_seconds_filtering_uses_timezone_utc() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    candidates = [
        WorktreeLeakCandidate(
            branch="feat/old",
            path="wt/old",
            is_merged=True,
            last_active_utc="2027-01-01T10:00:00+00:00",
        ),
        WorktreeLeakCandidate(
            branch="feat/recent",
            path="wt/recent",
            is_merged=True,
            last_active_utc="2027-01-01T11:55:00Z",
        ),
        WorktreeLeakCandidate(
            branch="feat/unknown",
            path="wt/unknown",
            is_merged=True,
            last_active_utc="",
        ),
    ]
    plan = plan_branch_and_worktree_gc(
        candidates,
        min_idle_seconds=3600.0,
        now_utc=now,
    )

    assert plan.removed_worktree_paths == ("wt/old",)
    assert plan.deleted_branches == ("feat/old",)
    protected_targets = {target for target, _ in plan.protected_reasons}
    assert {"wt/recent", "wt/unknown"} <= protected_targets


def test_plan_volume_and_branch_gc_integration_and_backward_compat() -> None:
    volumes = [VolumeSnapshot(volume_path="vol/a", free_mb=4096.0, total_mb=10240.0)]
    worktrees = [
        WorktreeEntry(path="wt/old", branch="feat/old", is_merged=True, estimated_mb=100.0),
    ]
    candidates = [
        WorktreeLeakCandidate(branch="feat/old", path="wt/old", is_merged=True, estimated_mb=100.0),
    ]

    direct_plan = plan_disk_floor_reclaim(worktrees, volumes)
    vol_plan, gc_plan = plan_volume_and_branch_gc(worktrees, volumes, candidates)

    assert vol_plan.target_volume == direct_plan.target_volume == "vol/a"
    assert vol_plan.reclaimed_paths == direct_plan.reclaimed_paths == ("wt/old",)
    assert gc_plan.removed_worktree_paths == ("wt/old",)
    assert gc_plan.deleted_branches == ("feat/old",)
    _assert_commands_safe(gc_plan)


def test_pure_stdlib_py310_timezone_utc_only() -> None:
    source = inspect.getsource(branch_and_worktree_gc)
    assert "timezone.utc" in source
    assert "datetime.UTC" not in source
