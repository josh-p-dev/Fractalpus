"""Zero-downtime worktree disk-floor auto-reclaimer and multi-volume balancer.

Selects the highest-headroom volume strictly above a configured free-disk floor
and builds safe ``git worktree remove`` reclamation plans for merged or idle
worktrees while strictly protecting active or dirty worktrees.

Uses only the Python 3.10+ standard library and contains no artificial static
worktree ceilings.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from fractalpus.scale_ops.branch_and_worktree_gc import (
    BranchGCPlan,
    WorktreeLeakCandidate,
    plan_branch_and_worktree_gc,
)

_DEFAULT_DISK_FLOOR_MB = 2048.0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_non_negative_finite(value: float) -> float:
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        return 0.0
    return numeric


def _validate_disk_floor_mb(disk_floor_mb: float) -> float:
    floor = float(disk_floor_mb)
    if not math.isfinite(floor) or floor < 0.0:
        raise ValueError(f"disk_floor_mb must be a finite non-negative number, got {disk_floor_mb!r}")
    return floor


@dataclass(frozen=True)
class VolumeSnapshot:
    """Point-in-time free-space snapshot for a single filesystem volume."""

    volume_path: str
    free_mb: float
    total_mb: float = 0.0
    label: str = ""
    sampled_utc: str = ""

    @property
    def free_pct(self) -> float:
        """Percentage of total volume space currently free (0.0..100.0)."""
        if not math.isfinite(self.total_mb) or self.total_mb <= 0.0:
            return 0.0
        free = _safe_non_negative_finite(self.free_mb)
        return min(100.0, max(0.0, (free / self.total_mb) * 100.0))


@dataclass(frozen=True)
class WorktreeEntry:
    """Metadata describing a single git worktree considered for reclamation."""

    path: str
    branch: str = ""
    volume_path: str = ""
    estimated_mb: float = 0.0
    is_merged: bool = False
    is_idle: bool = False
    is_active: bool = False
    is_dirty: bool = False
    last_active_utc: str = ""


@dataclass(frozen=True)
class VolumeBalancePlan:
    """Pure plan for target volume routing and safe worktree reclamation."""

    target_volume: str | None
    reclaim_commands: tuple[list[str], ...]
    reclaimed_paths: tuple[str, ...]
    protected_paths: tuple[str, ...]
    estimated_reclaim_mb: float
    reason: str
    created_utc: str = ""


def select_target_volume(
    volumes: Sequence[VolumeSnapshot],
    *,
    disk_floor_mb: float = _DEFAULT_DISK_FLOOR_MB,
) -> VolumeSnapshot:
    """Select the highest-headroom volume strictly above ``disk_floor_mb``.

    Raises:
        ValueError: If ``volumes`` is empty, ``disk_floor_mb`` is invalid, or
            every volume is at or below ``disk_floor_mb`` (or non-finite).
    """
    floor = _validate_disk_floor_mb(disk_floor_mb)
    if not volumes:
        raise ValueError("No volumes provided for target volume selection")

    eligible: list[VolumeSnapshot] = [
        vol
        for vol in volumes
        if math.isfinite(vol.free_mb) and vol.free_mb > floor
    ]
    if not eligible:
        raise ValueError(
            f"All {len(volumes)} volume(s) are at or below disk_floor_mb={floor:.1f} MB"
        )

    return max(eligible, key=lambda vol: (float(vol.free_mb), vol.volume_path))


def plan_disk_floor_reclaim(
    worktrees: Sequence[WorktreeEntry],
    volumes: Sequence[VolumeSnapshot],
    *,
    disk_floor_mb: float = _DEFAULT_DISK_FLOOR_MB,
    target_volume: str | None = None,
) -> VolumeBalancePlan:
    """Build a safe reclamation plan using strictly ``git worktree remove``.

    Only worktrees marked ``is_merged`` or ``is_idle`` are eligible for
    reclamation. Worktrees marked ``is_active`` or ``is_dirty`` are always
    protected, even if ``is_merged`` or ``is_idle`` is also set.
    """
    floor = _validate_disk_floor_mb(disk_floor_mb)

    chosen_target: str | None = target_volume
    if chosen_target is None and volumes:
        try:
            chosen_target = select_target_volume(
                volumes, disk_floor_mb=floor
            ).volume_path
        except ValueError:
            chosen_target = None

    low_volumes = [
        vol.volume_path
        for vol in volumes
        if (not math.isfinite(vol.free_mb)) or vol.free_mb <= floor
    ]

    reclaim_commands: list[list[str]] = []
    reclaimed_paths: list[str] = []
    protected_paths: list[str] = []
    estimated_reclaim_mb = 0.0

    for wt in worktrees:
        if wt.is_active or wt.is_dirty:
            protected_paths.append(wt.path)
            continue
        if wt.is_merged or wt.is_idle:
            reclaimed_paths.append(wt.path)
            reclaim_commands.append(["git", "worktree", "remove", wt.path])
            estimated_reclaim_mb += _safe_non_negative_finite(wt.estimated_mb)
        else:
            protected_paths.append(wt.path)

    if low_volumes:
        reason = (
            f"{len(low_volumes)} volume(s) at or below {floor:.1f} MB floor; "
            f"planned {len(reclaimed_paths)} reclaim(s), protected {len(protected_paths)}"
        )
    else:
        reason = (
            f"All volumes above {floor:.1f} MB floor; "
            f"planned {len(reclaimed_paths)} reclaim(s), protected {len(protected_paths)}"
        )

    return VolumeBalancePlan(
        target_volume=chosen_target,
        reclaim_commands=tuple(reclaim_commands),
        reclaimed_paths=tuple(reclaimed_paths),
        protected_paths=tuple(protected_paths),
        estimated_reclaim_mb=estimated_reclaim_mb,
        reason=reason,
        created_utc=_utc_now_iso(),
    )


def plan_volume_and_branch_gc(
    worktrees: Sequence[WorktreeEntry],
    volumes: Sequence[VolumeSnapshot],
    candidates: Sequence[WorktreeLeakCandidate],
    *,
    disk_floor_mb: float = _DEFAULT_DISK_FLOOR_MB,
    target_volume: str | None = None,
    protected_branches: Sequence[str] = (),
    min_idle_seconds: float | None = None,
    now_utc: datetime | str | None = None,
) -> tuple[VolumeBalancePlan, BranchGCPlan]:
    """Compose disk-floor worktree reclamation with safe branch/worktree GC."""
    volume_plan = plan_disk_floor_reclaim(
        worktrees,
        volumes,
        disk_floor_mb=disk_floor_mb,
        target_volume=target_volume,
    )
    gc_plan = plan_branch_and_worktree_gc(
        candidates,
        protected_branches=protected_branches,
        min_idle_seconds=min_idle_seconds,
        now_utc=now_utc,
    )
    return volume_plan, gc_plan


__all__ = [
    "BranchGCPlan",
    "VolumeBalancePlan",
    "VolumeSnapshot",
    "WorktreeEntry",
    "WorktreeLeakCandidate",
    "plan_branch_and_worktree_gc",
    "plan_disk_floor_reclaim",
    "plan_volume_and_branch_gc",
    "select_target_volume",
]
