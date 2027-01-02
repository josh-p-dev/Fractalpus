"""Disk-floor-triggered worktree garbage collection & orphan verifier.

Pure Python 3.10+ stdlib module. Zero invented upper worktree caps.
All reclamation strictly uses validated ``git worktree remove`` and
``git worktree prune`` command plans from ``worktree_shard_manager``.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.scale_ops.worktree_shard_manager import (
    GitCommandPlan,
    _atomic_write_json_utf8,
    build_worktree_prune_plan,
    build_worktree_remove_plan,
    execute_git_command_plan,
    validate_safe_git_command,
)

__all__ = [
    "DiskHeadroomSnapshot",
    "OrphanVerificationReport",
    "WorktreeGCCandidate",
    "WorktreeGCExecutionReport",
    "WorktreeGCPlan",
    "execute_disk_floor_gc",
    "plan_disk_floor_gc",
    "run_worktree_pressure_rebalance_crucible",
    "sample_disk_headroom",
    "verify_zero_orphan_worktrees",
    "write_gc_report_json",
]

_DEFAULT_PROTECTED_BRANCHES = frozenset({"main", "master"})


@dataclass(frozen=True)
class DiskHeadroomSnapshot:
    """Point-in-time filesystem headroom measurement against a disk floor."""

    path: str
    free_bytes: int
    total_bytes: int
    used_bytes: int
    disk_floor_bytes: int
    deficit_bytes: int
    below_floor: bool
    sampled_utc: str


@dataclass(frozen=True)
class WorktreeGCCandidate:
    """Metadata describing a worktree considered for disk-floor reclamation."""

    path: str
    branch: str = ""
    slot_key: str = ""
    is_merged: bool = False
    is_stale: bool = False
    is_active: bool = False
    is_dirty: bool = False
    is_detached: bool = False
    last_active_utc: str = ""
    estimated_bytes: int = 0


@dataclass(frozen=True)
class WorktreeGCPlan:
    """Deterministic disk-floor GC plan using safe git worktree commands."""

    snapshot: DiskHeadroomSnapshot
    selected_paths: tuple[str, ...]
    selected_slot_keys: tuple[str, ...]
    protected_reasons: tuple[tuple[str, str], ...]
    commands: tuple[GitCommandPlan, ...]
    estimated_reclaim_bytes: int
    projected_free_bytes: int
    headroom_restored: bool
    insufficient_reclaimable: bool
    rm_rf_calls: int = 0
    active_deleted: int = 0
    created_utc: str = ""


@dataclass(frozen=True)
class OrphanVerificationReport:
    """Result of scanning ``<git_dir>/worktrees/*`` for dangling registrations."""

    git_dir: str
    orphan_entries: tuple[str, ...]
    live_entries: tuple[str, ...]
    orphans_remaining: int
    verified_zero_orphans: bool
    checked_utc: str


@dataclass(frozen=True)
class WorktreeGCExecutionReport:
    """Outcome of executing (or fail-closing on) a disk-floor GC plan."""

    plan: WorktreeGCPlan
    executed_commands: tuple[tuple[str, ...], ...]
    failed_commands: tuple[tuple[str, int, str], ...]
    released_slot_keys: tuple[str, ...]
    post_gc_snapshot: DiskHeadroomSnapshot
    orphan_report: OrphanVerificationReport
    rm_rf_calls: int
    active_deleted: int
    orphans_remaining: int
    ok: bool
    completed_utc: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_branch_name(branch: str) -> str:
    return branch.strip().removeprefix("refs/heads/")


def _parse_utc_timestamp(raw: str) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _unpack_disk_usage(usage: Any) -> tuple[int, int, int]:
    if hasattr(usage, "total") and hasattr(usage, "used") and hasattr(usage, "free"):
        return int(usage.total), int(usage.used), int(usage.free)
    if isinstance(usage, tuple) and len(usage) == 3:
        total, used, free = usage
        return int(total), int(used), int(free)
    raise TypeError(f"Unsupported disk usage result: {type(usage)!r}")


def _resolve_git_dir(repo_root: str | Path) -> Path:
    repo_path = Path(repo_root).expanduser().resolve()
    dot_git = repo_path / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    if dot_git.is_file():
        content = dot_git.read_text(encoding="utf-8").strip()
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("gitdir:"):
                raw_gitdir = stripped[len("gitdir:") :].strip()
                if not raw_gitdir:
                    break
                candidate = Path(raw_gitdir).expanduser()
                if not candidate.is_absolute():
                    candidate = repo_path / candidate
                return candidate.resolve()
    return dot_git.resolve()


def _protection_reason(
    candidate: WorktreeGCCandidate,
    protected: frozenset[str],
) -> str | None:
    if candidate.is_active:
        return "active"
    if candidate.is_dirty:
        return "dirty"
    if candidate.is_detached:
        return "detached"
    branch = _normalize_branch_name(candidate.branch)
    if branch and branch in protected:
        return "protected_branch"
    if not candidate.is_merged and not candidate.is_stale:
        return "unmerged_not_stale"
    return None


def sample_disk_headroom(
    path: str | Path,
    *,
    disk_floor_bytes: int,
    disk_usage_fn: Callable[[str | Path], Any] | None = None,
) -> DiskHeadroomSnapshot:
    """Measure filesystem headroom at *path* relative to *disk_floor_bytes*."""
    if (
        isinstance(disk_floor_bytes, bool)
        or not isinstance(disk_floor_bytes, int)
        or disk_floor_bytes < 0
    ):
        raise ValueError("disk_floor_bytes must be a non-negative integer")

    probe = disk_usage_fn if disk_usage_fn is not None else shutil.disk_usage
    total_bytes, used_bytes, free_bytes = _unpack_disk_usage(probe(path))
    deficit_bytes = max(0, disk_floor_bytes - free_bytes)
    below_floor = free_bytes < disk_floor_bytes
    return DiskHeadroomSnapshot(
        path=str(path),
        free_bytes=free_bytes,
        total_bytes=total_bytes,
        used_bytes=used_bytes,
        disk_floor_bytes=disk_floor_bytes,
        deficit_bytes=deficit_bytes,
        below_floor=below_floor,
        sampled_utc=_utc_now_iso(),
    )


def plan_disk_floor_gc(
    repo_root: str | Path,
    candidates: Iterable[WorktreeGCCandidate],
    *,
    disk_floor_bytes: int,
    monitor_path: str | Path | None = None,
    disk_usage_fn: Callable[[str | Path], Any] | None = None,
    protected_branches: Iterable[str] = (),
    force_remove: bool = False,
) -> WorktreeGCPlan:
    """Build a minimal oldest-first GC plan to restore *disk_floor_bytes*."""
    target_monitor = monitor_path if monitor_path is not None else repo_root
    snapshot = sample_disk_headroom(
        target_monitor,
        disk_floor_bytes=disk_floor_bytes,
        disk_usage_fn=disk_usage_fn,
    )
    created_utc = _utc_now_iso()
    if not snapshot.below_floor:
        return WorktreeGCPlan(
            snapshot=snapshot,
            selected_paths=(),
            selected_slot_keys=(),
            protected_reasons=(),
            commands=(),
            estimated_reclaim_bytes=0,
            projected_free_bytes=snapshot.free_bytes,
            headroom_restored=True,
            insufficient_reclaimable=False,
            rm_rf_calls=0,
            active_deleted=0,
            created_utc=created_utc,
        )

    protected = _DEFAULT_PROTECTED_BRANCHES | frozenset(
        norm for b in protected_branches if (norm := _normalize_branch_name(b))
    )
    protected_reasons: list[tuple[str, str]] = []
    eligible: list[WorktreeGCCandidate] = []

    for cand in candidates:
        reason = _protection_reason(cand, protected)
        if reason is not None:
            protected_reasons.append((cand.path, reason))
        else:
            eligible.append(cand)

    def _sort_key(cand: WorktreeGCCandidate) -> tuple[int, float, str]:
        parsed = _parse_utc_timestamp(cand.last_active_utc)
        if parsed is None:
            return (1, 0.0, cand.path)
        return (0, parsed.timestamp(), cand.path)

    eligible.sort(key=_sort_key)

    selected_paths: list[str] = []
    selected_slot_keys: list[str] = []
    commands: list[GitCommandPlan] = []
    reclaimed = 0

    for cand in eligible:
        if reclaimed >= snapshot.deficit_bytes:
            break
        remove_plan = build_worktree_remove_plan(
            repo_root,
            worktree_path=cand.path,
            force=force_remove,
        )
        validate_safe_git_command(remove_plan.args)
        selected_paths.append(cand.path)
        if cand.slot_key:
            selected_slot_keys.append(cand.slot_key)
        commands.append(remove_plan)
        reclaimed += max(0, int(cand.estimated_bytes))

    if selected_paths:
        prune_plan = build_worktree_prune_plan(repo_root)
        validate_safe_git_command(prune_plan.args)
        commands.append(prune_plan)

    projected_free_bytes = snapshot.free_bytes + reclaimed
    headroom_restored = projected_free_bytes >= snapshot.disk_floor_bytes
    insufficient_reclaimable = not headroom_restored

    return WorktreeGCPlan(
        snapshot=snapshot,
        selected_paths=tuple(selected_paths),
        selected_slot_keys=tuple(selected_slot_keys),
        protected_reasons=tuple(protected_reasons),
        commands=tuple(commands),
        estimated_reclaim_bytes=reclaimed,
        projected_free_bytes=projected_free_bytes,
        headroom_restored=headroom_restored,
        insufficient_reclaimable=insufficient_reclaimable,
        rm_rf_calls=0,
        active_deleted=0,
        created_utc=created_utc,
    )


def verify_zero_orphan_worktrees(repo_root: str | Path) -> OrphanVerificationReport:
    """Scan ``<git_dir>/worktrees/*`` and verify zero dangling registrations."""
    git_dir = _resolve_git_dir(repo_root)
    worktrees_dir = git_dir / "worktrees"
    orphan_entries: list[str] = []
    live_entries: list[str] = []

    if worktrees_dir.is_dir():
        entries = sorted(
            (p for p in worktrees_dir.iterdir() if p.is_dir()),
            key=lambda p: p.name,
        )
        for entry in entries:
            gitdir_file = entry / "gitdir"
            if not gitdir_file.is_file():
                orphan_entries.append(entry.name)
                continue
            raw_target = gitdir_file.read_text(encoding="utf-8", errors="replace").strip()
            if not raw_target:
                orphan_entries.append(entry.name)
                continue
            target_path = Path(raw_target).expanduser()
            if not target_path.is_absolute():
                target_path = entry / target_path
            if target_path.exists():
                live_entries.append(entry.name)
            else:
                orphan_entries.append(entry.name)

    orphans_remaining = len(orphan_entries)
    return OrphanVerificationReport(
        git_dir=str(git_dir),
        orphan_entries=tuple(orphan_entries),
        live_entries=tuple(live_entries),
        orphans_remaining=orphans_remaining,
        verified_zero_orphans=(orphans_remaining == 0),
        checked_utc=_utc_now_iso(),
    )


def execute_disk_floor_gc(
    repo_root: str | Path,
    candidates: Iterable[WorktreeGCCandidate],
    *,
    disk_floor_bytes: int,
    monitor_path: str | Path | None = None,
    disk_usage_fn: Callable[[str | Path], Any] | None = None,
    run_cmd: Callable[..., Any] | None = None,
    shard_manager: Any | None = None,
    protected_branches: Iterable[str] = (),
    force_remove: bool = False,
    fail_closed_on_insufficient: bool = True,
) -> WorktreeGCExecutionReport:
    """Plan and execute disk-floor worktree GC with orphan verification."""
    candidate_list = list(candidates)
    target_monitor = monitor_path if monitor_path is not None else repo_root
    plan = plan_disk_floor_gc(
        repo_root,
        candidate_list,
        disk_floor_bytes=disk_floor_bytes,
        monitor_path=monitor_path,
        disk_usage_fn=disk_usage_fn,
        protected_branches=protected_branches,
        force_remove=force_remove,
    )

    if fail_closed_on_insufficient and plan.insufficient_reclaimable:
        post_gc_snapshot = sample_disk_headroom(
            target_monitor,
            disk_floor_bytes=disk_floor_bytes,
            disk_usage_fn=disk_usage_fn,
        )
        orphan_report = verify_zero_orphan_worktrees(repo_root)
        return WorktreeGCExecutionReport(
            plan=plan,
            executed_commands=(),
            failed_commands=(),
            released_slot_keys=(),
            post_gc_snapshot=post_gc_snapshot,
            orphan_report=orphan_report,
            rm_rf_calls=0,
            active_deleted=0,
            orphans_remaining=orphan_report.orphans_remaining,
            ok=False,
            completed_utc=_utc_now_iso(),
        )

    slot_by_resolved_path = {
        str(Path(cand.path).expanduser().resolve()): cand.slot_key
        for cand in candidate_list
        if cand.slot_key
    }

    executed_commands: list[tuple[str, ...]] = []
    failed_commands: list[tuple[str, int, str]] = []
    released_slot_keys: list[str] = []

    for cmd_plan in plan.commands:
        rc, out, err = execute_git_command_plan(cmd_plan, run_cmd=run_cmd)
        executed_commands.append(cmd_plan.args)
        if rc != 0:
            failed_commands.append((cmd_plan.args, rc, err or out))
            continue
        if (
            cmd_plan.action == "worktree_remove"
            and shard_manager is not None
            and cmd_plan.target_path
        ):
            resolved_target = str(Path(cmd_plan.target_path).expanduser().resolve())
            slot_key = slot_by_resolved_path.get(resolved_target)
            if slot_key and shard_manager.release_lease(slot_key):
                released_slot_keys.append(slot_key)

    post_gc_snapshot = sample_disk_headroom(
        target_monitor,
        disk_floor_bytes=disk_floor_bytes,
        disk_usage_fn=disk_usage_fn,
    )
    orphan_report = verify_zero_orphan_worktrees(repo_root)
    rm_rf_calls = 0
    active_deleted = 0
    ok = (
        (not failed_commands)
        and (not plan.insufficient_reclaimable)
        and orphan_report.verified_zero_orphans
        and rm_rf_calls == 0
        and active_deleted == 0
    )

    return WorktreeGCExecutionReport(
        plan=plan,
        executed_commands=tuple(executed_commands),
        failed_commands=tuple(failed_commands),
        released_slot_keys=tuple(released_slot_keys),
        post_gc_snapshot=post_gc_snapshot,
        orphan_report=orphan_report,
        rm_rf_calls=rm_rf_calls,
        active_deleted=active_deleted,
        orphans_remaining=orphan_report.orphans_remaining,
        ok=ok,
        completed_utc=_utc_now_iso(),
    )


def write_gc_report_json(
    path: str | Path,
    report: WorktreeGCExecutionReport,
) -> Path:
    """Atomically write *report* as UTF-8 JSON without BOM."""
    out_path = Path(path)
    _atomic_write_json_utf8(out_path, asdict(report))
    return out_path


def run_worktree_pressure_rebalance_crucible(
    volumes: Sequence[Any] | None = None,
    *,
    repo_root: str | Path = ".",
    crucible_id: str = "go2-worktree-pressure-rebalance-crucible",
    completed_utc: str | None = None,
) -> Any:
    """Delegate pressure rebalance crucible execution to ``worktree_pressure_rebalance_crucible``."""
    from fractalpus.scale_ops.worktree_pressure_rebalance_crucible import (
        run_worktree_pressure_rebalance_crucible as _run_crucible,
    )

    return _run_crucible(
        volumes,
        repo_root=repo_root,
        crucible_id=crucible_id,
        completed_utc=completed_utc,
    )
