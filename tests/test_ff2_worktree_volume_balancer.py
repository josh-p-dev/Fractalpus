"""Behavioral and adversarial tests for FF-2 worktree volume balancer."""

from __future__ import annotations

import ast
import math
import re
from pathlib import Path

import pytest

from fractalpus.scale_ops.adaptive_concurrency_governor import (
    AdaptiveConcurrencyGovernor,
    ResourceTelemetry,
)
from fractalpus.scale_ops.worktree_volume_balancer import (
    VolumeSnapshot,
    WorktreeEntry,
    plan_disk_floor_reclaim,
    select_target_volume,
)

_MODULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "fractalpus"
    / "scale_ops"
    / "worktree_volume_balancer.py"
)


class TestSelectTargetVolume:
    """Tests for target volume selection and fail-closed boundaries."""

    def test_selects_highest_headroom_unsorted_volumes(self) -> None:
        volumes = [
            VolumeSnapshot(volume_path="/mnt/vol-a", free_mb=3000.0, total_mb=10000.0),
            VolumeSnapshot(volume_path="/mnt/vol-c", free_mb=9500.0, total_mb=10000.0),
            VolumeSnapshot(volume_path="/mnt/vol-b", free_mb=6200.0, total_mb=10000.0),
        ]
        chosen = select_target_volume(volumes, disk_floor_mb=2048.0)
        assert chosen.volume_path == "/mnt/vol-c"
        assert chosen.free_mb == 9500.0

    def test_ignores_nan_and_inf_volumes_when_finite_candidate_exists(self) -> None:
        volumes = [
            VolumeSnapshot(volume_path="/mnt/vol-nan", free_mb=float("nan"), total_mb=10000.0),
            VolumeSnapshot(volume_path="/mnt/vol-inf", free_mb=float("inf"), total_mb=10000.0),
            VolumeSnapshot(volume_path="/mnt/vol-ninf", free_mb=float("-inf"), total_mb=10000.0),
            VolumeSnapshot(volume_path="/mnt/vol-ok", free_mb=4096.0, total_mb=10000.0),
        ]
        chosen = select_target_volume(volumes, disk_floor_mb=2048.0)
        assert chosen.volume_path == "/mnt/vol-ok"

    def test_tie_break_is_deterministic_by_volume_path(self) -> None:
        volumes = [
            VolumeSnapshot(volume_path="/mnt/vol-a", free_mb=5000.0, total_mb=10000.0),
            VolumeSnapshot(volume_path="/mnt/vol-b", free_mb=5000.0, total_mb=10000.0),
        ]
        chosen = select_target_volume(volumes, disk_floor_mb=2048.0)
        assert chosen.volume_path == "/mnt/vol-b"

    def test_fails_closed_on_empty_volume_list(self) -> None:
        with pytest.raises(ValueError, match="No volumes provided"):
            select_target_volume([], disk_floor_mb=2048.0)

    def test_fails_closed_when_all_volumes_below_floor(self) -> None:
        volumes = [
            VolumeSnapshot(volume_path="/mnt/vol-a", free_mb=512.0, total_mb=10000.0),
            VolumeSnapshot(volume_path="/mnt/vol-b", free_mb=1024.0, total_mb=10000.0),
        ]
        with pytest.raises(ValueError, match="at or below disk_floor_mb"):
            select_target_volume(volumes, disk_floor_mb=2048.0)

    def test_fails_closed_on_exact_floor_boundary(self) -> None:
        volumes = [
            VolumeSnapshot(volume_path="/mnt/vol-a", free_mb=2048.0, total_mb=10000.0),
        ]
        with pytest.raises(ValueError, match="at or below disk_floor_mb"):
            select_target_volume(volumes, disk_floor_mb=2048.0)

    def test_fails_closed_when_all_volumes_non_finite(self) -> None:
        volumes = [
            VolumeSnapshot(volume_path="/mnt/vol-nan", free_mb=float("nan"), total_mb=10000.0),
            VolumeSnapshot(volume_path="/mnt/vol-inf", free_mb=float("inf"), total_mb=10000.0),
        ]
        with pytest.raises(ValueError, match="at or below disk_floor_mb"):
            select_target_volume(volumes, disk_floor_mb=2048.0)

    @pytest.mark.parametrize("bad_floor", [-1.0, float("nan"), float("inf"), float("-inf")])
    def test_fails_closed_on_invalid_disk_floor(self, bad_floor: float) -> None:
        volumes = [
            VolumeSnapshot(volume_path="/mnt/vol-a", free_mb=8192.0, total_mb=10000.0),
        ]
        with pytest.raises(ValueError, match="disk_floor_mb must be a finite non-negative"):
            select_target_volume(volumes, disk_floor_mb=bad_floor)


class TestPlanDiskFloorReclaim:
    """Tests for safe git-worktree-remove planning and adversarial protection."""

    def test_reclaims_only_merged_or_idle_using_git_worktree_remove(self) -> None:
        volumes = [
            VolumeSnapshot(volume_path="/mnt/vol-a", free_mb=1024.0, total_mb=10000.0),
            VolumeSnapshot(volume_path="/mnt/vol-b", free_mb=8192.0, total_mb=10000.0),
        ]
        worktrees = [
            WorktreeEntry(path="wt/merged-clean", estimated_mb=300.0, is_merged=True),
            WorktreeEntry(path="wt/idle-clean", estimated_mb=200.0, is_idle=True),
            WorktreeEntry(path="wt/neither", estimated_mb=150.0),
        ]
        plan = plan_disk_floor_reclaim(worktrees, volumes, disk_floor_mb=2048.0)

        assert plan.target_volume == "/mnt/vol-b"
        assert plan.reclaimed_paths == ("wt/merged-clean", "wt/idle-clean")
        assert plan.protected_paths == ("wt/neither",)
        assert plan.reclaim_commands == (
            ["git", "worktree", "remove", "wt/merged-clean"],
            ["git", "worktree", "remove", "wt/idle-clean"],
        )
        assert plan.estimated_reclaim_mb == pytest.approx(500.0)
        assert "1 volume(s) at or below" in plan.reason

    def test_adversarial_active_and_dirty_flags_always_protect(self) -> None:
        volumes = [
            VolumeSnapshot(volume_path="/mnt/vol-a", free_mb=500.0, total_mb=10000.0),
        ]
        worktrees = [
            WorktreeEntry(
                path="wt/merged-but-dirty",
                estimated_mb=400.0,
                is_merged=True,
                is_dirty=True,
            ),
            WorktreeEntry(
                path="wt/idle-but-active",
                estimated_mb=350.0,
                is_idle=True,
                is_active=True,
            ),
            WorktreeEntry(
                path="wt/all-flags-true",
                estimated_mb=500.0,
                is_merged=True,
                is_idle=True,
                is_active=True,
                is_dirty=True,
            ),
            WorktreeEntry(
                path="wt/safe-merged",
                estimated_mb=120.0,
                is_merged=True,
            ),
        ]
        plan = plan_disk_floor_reclaim(worktrees, volumes, disk_floor_mb=2048.0)

        assert plan.target_volume is None
        assert plan.reclaimed_paths == ("wt/safe-merged",)
        assert plan.reclaim_commands == (["git", "worktree", "remove", "wt/safe-merged"],)
        assert plan.protected_paths == (
            "wt/merged-but-dirty",
            "wt/idle-but-active",
            "wt/all-flags-true",
        )
        assert plan.estimated_reclaim_mb == pytest.approx(120.0)


class TestVolumeSnapshotFreePct:
    """Tests for VolumeSnapshot.free_pct edge cases."""

    @pytest.mark.parametrize(
        "total_mb",
        [0.0, -100.0, float("nan"), float("inf"), float("-inf")],
    )
    def test_free_pct_handles_non_positive_and_non_finite_total(self, total_mb: float) -> None:
        snap = VolumeSnapshot(volume_path="/mnt/vol-a", free_mb=500.0, total_mb=total_mb)
        assert snap.free_pct == 0.0

    def test_free_pct_normal_and_clamped_values(self) -> None:
        normal = VolumeSnapshot(volume_path="/mnt/vol-a", free_mb=250.0, total_mb=1000.0)
        assert normal.free_pct == pytest.approx(25.0)
        assert math.isclose(
            VolumeSnapshot(volume_path="/mnt/vol-a", free_mb=1500.0, total_mb=1000.0).free_pct,
            100.0,
        )
        assert (
            VolumeSnapshot(volume_path="/mnt/vol-a", free_mb=-50.0, total_mb=1000.0).free_pct == 0.0
        )


class TestSourceAndAstHygiene:
    """Static source/AST hygiene guard for worktree_volume_balancer.py."""

    def test_no_destructive_delete_or_invented_caps_or_py311_utc_import(self) -> None:
        source = _MODULE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(_MODULE_PATH))

        assert "rm -rf" not in source
        assert "shutil.rmtree" not in source
        assert "from datetime import UTC" not in source

        forbidden_name_patterns = (
            re.compile(r"HARD_CAP_"),
            re.compile(r"MAX_WORKERS"),
            re.compile(r"MAX_WORKTREES"),
            re.compile(r"clamp_.*_concurrency"),
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                for pat in forbidden_name_patterns:
                    assert not pat.search(node.id), f"Forbidden identifier: {node.id}"
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                for pat in forbidden_name_patterns:
                    assert not pat.search(node.name), f"Forbidden definition: {node.name}"


class TestGovernorDelegation:
    """Tests that AdaptiveConcurrencyGovernor delegates cleanly without breaking recommend()."""

    def test_plan_volume_balance_delegates_and_recommend_still_works(self) -> None:
        telemetry = ResourceTelemetry(
            free_ram_mb=8192.0,
            total_ram_mb=16384.0,
            cpu_util_pct=20.0,
            cpu_count=8,
            free_disk_mb=10240.0,
        )
        governor = AdaptiveConcurrencyGovernor(
            sampler=lambda **_: telemetry,
            critical_disk_mb=1024.0,
        )

        rec = governor.recommend()
        assert rec >= 1

        volumes = [
            VolumeSnapshot(volume_path="/mnt/vol-a", free_mb=512.0, total_mb=10000.0),
            VolumeSnapshot(volume_path="/mnt/vol-b", free_mb=4096.0, total_mb=10000.0),
        ]
        worktrees = [
            WorktreeEntry(path="wt/old-merged", estimated_mb=256.0, is_merged=True),
            WorktreeEntry(path="wt/live-active", estimated_mb=512.0, is_active=True),
        ]
        plan = governor.plan_volume_balance(worktrees, volumes)

        assert plan.target_volume == "/mnt/vol-b"
        assert plan.reclaim_commands == (["git", "worktree", "remove", "wt/old-merged"],)
        assert plan.protected_paths == ("wt/live-active",)
        assert plan.estimated_reclaim_mb == pytest.approx(256.0)
