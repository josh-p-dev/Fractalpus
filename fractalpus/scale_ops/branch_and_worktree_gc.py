"""Pure git branch and worktree garbage-collection planner.

Builds safe ``git worktree remove`` and ``git branch -d`` plans for merged,
clean, idle worktrees and branches while strictly protecting ``main``,
``master``, caller-specified protected branches, active/dirty worktrees (and
their attached branches), unmerged refs, and detached HEAD refs.

Uses only the Python 3.10+ standard library (``datetime.timezone.utc``) and
never emits destructive shell commands or ``git branch -D``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

_DEFAULT_PROTECTED_BRANCHES: frozenset[str] = frozenset({"main", "master"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _safe_non_negative_finite(value: float) -> float:
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        return 0.0
    return numeric


def _parse_utc_timestamp(value: datetime | str) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class WorktreeLeakCandidate:
    """Metadata describing a candidate worktree and/or branch for GC."""

    branch: str = ""
    path: str = ""
    is_merged: bool = False
    is_dirty: bool = False
    is_active: bool = False
    is_detached: bool = False
    is_retired: bool = False
    last_active_utc: str = ""
    estimated_mb: float = 0.0


def is_sniper_or_pool_worktree(
    path: str,
    branch: str = "",
    target_prefixes: tuple[str, ...] = ("pool/", "sniper/"),
) -> bool:
    """Return True if *branch* or *path* basename identifies a sniper or pool worktree."""
    branch_lower = branch.strip().removeprefix("refs/heads/").lower()
    if branch_lower and any(branch_lower.startswith(p.lower()) for p in target_prefixes):
        return True
    name_lower = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower() if path else ""
    if not name_lower:
        return False
    tokens = tuple(p.rstrip("/").lower() for p in target_prefixes if p.strip())
    return any(
        name_lower.startswith((f"{tok}-", f"{tok}_"))
        or f"-{tok}-" in name_lower
        or f"_{tok}_" in name_lower
        for tok in tokens
    )


@dataclass(frozen=True)
class BranchGCPlan:
    """Pure plan ordering safe worktree removals before safe branch deletes."""

    remove_worktree_commands: tuple[list[str], ...]
    delete_branch_commands: tuple[list[str], ...]
    removed_worktree_paths: tuple[str, ...]
    deleted_branches: tuple[str, ...]
    protected_reasons: tuple[tuple[str, str], ...]
    estimated_reclaim_mb: float
    summary: str
    created_utc: str = ""

    @property
    def all_commands(self) -> tuple[list[str], ...]:
        """Return all planned commands with worktree removals before branch deletes."""
        return self.remove_worktree_commands + self.delete_branch_commands


def plan_branch_and_worktree_gc(
    candidates: Sequence[WorktreeLeakCandidate],
    *,
    protected_branches: Iterable[str] = (),
    min_idle_seconds: float | None = None,
    now_utc: datetime | str | None = None,
) -> BranchGCPlan:
    """Plan safe ``git worktree remove`` and ``git branch -d`` operations.

    Never emits ``rm -rf``, ``shutil.rmtree``, or ``git branch -D``.
    """
    if min_idle_seconds is not None:
        min_idle = float(min_idle_seconds)
        if not math.isfinite(min_idle) or min_idle < 0.0:
            raise ValueError(
                f"min_idle_seconds must be a finite non-negative number, got {min_idle_seconds!r}"
            )
    else:
        min_idle = None

    reference_now: datetime | None = None
    if min_idle is not None:
        if now_utc is None:
            reference_now = _utc_now()
        else:
            parsed_now = _parse_utc_timestamp(now_utc)
            if parsed_now is None:
                raise ValueError(f"Invalid now_utc timestamp: {now_utc!r}")
            reference_now = parsed_now

    protected_branch_set = set(_DEFAULT_PROTECTED_BRANCHES)
    for name in protected_branches:
        stripped = name.strip()
        if stripped:
            protected_branch_set.add(stripped)

    # First pass: collect branches attached to any dirty/active/unmerged worktree
    # so a duplicate clean entry cannot accidentally delete them.
    blocked_branches: dict[str, str] = {}
    for cand in candidates:
        branch = cand.branch.strip()
        if not branch or cand.is_detached:
            continue
        if cand.is_dirty:
            blocked_branches.setdefault(branch, "attached worktree is dirty")
        elif cand.is_active:
            blocked_branches.setdefault(branch, "attached worktree is active")
        elif not cand.is_merged:
            blocked_branches.setdefault(branch, "branch is unmerged")

    remove_worktree_commands: list[list[str]] = []
    delete_branch_commands: list[list[str]] = []
    removed_worktree_paths: list[str] = []
    deleted_branches: list[str] = []
    protected_reasons: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    seen_branches: set[str] = set()
    estimated_reclaim_mb = 0.0

    for cand in candidates:
        path = cand.path.strip()
        branch = cand.branch.strip()
        label = path or branch or "<empty>"

        if cand.is_dirty:
            protected_reasons.append((label, "worktree is dirty"))
            if branch and not cand.is_detached:
                protected_reasons.append((branch, "attached worktree is dirty"))
            continue

        if cand.is_active:
            protected_reasons.append((label, "worktree is active"))
            if branch and not cand.is_detached:
                protected_reasons.append((branch, "attached worktree is active"))
            continue

        if not cand.is_merged:
            protected_reasons.append((label, "branch/worktree is unmerged"))
            continue

        if min_idle is not None and reference_now is not None:
            last_active = _parse_utc_timestamp(cand.last_active_utc)
            if last_active is None:
                protected_reasons.append(
                    (label, "missing or invalid last_active_utc for idle check")
                )
                continue
            idle_seconds = (reference_now - last_active).total_seconds()
            if idle_seconds < min_idle:
                protected_reasons.append(
                    (
                        label,
                        f"idle for {idle_seconds:.1f}s, below min_idle_seconds={min_idle:.1f}s",
                    )
                )
                continue

        if path:
            if path not in seen_paths:
                seen_paths.add(path)
                removed_worktree_paths.append(path)
                remove_worktree_commands.append(["git", "worktree", "remove", path])
                estimated_reclaim_mb += _safe_non_negative_finite(cand.estimated_mb)
        elif not branch:
            protected_reasons.append((label, "missing both path and branch"))
            continue

        if cand.is_detached:
            protected_reasons.append((label, "detached HEAD protected from branch deletion"))
            continue

        if not branch:
            protected_reasons.append((label, "blank branch name protected from branch deletion"))
            continue

        if branch in protected_branch_set:
            protected_reasons.append((branch, "protected branch"))
            continue

        if branch in blocked_branches:
            protected_reasons.append((branch, blocked_branches[branch]))
            continue

        if branch not in seen_branches:
            seen_branches.add(branch)
            deleted_branches.append(branch)
            delete_branch_commands.append(["git", "branch", "-d", branch])

    summary = (
        f"Planned {len(removed_worktree_paths)} worktree removal(s) and "
        f"{len(deleted_branches)} branch deletion(s); "
        f"{len(protected_reasons)} protection(s) recorded"
    )

    return BranchGCPlan(
        remove_worktree_commands=tuple(remove_worktree_commands),
        delete_branch_commands=tuple(delete_branch_commands),
        removed_worktree_paths=tuple(removed_worktree_paths),
        deleted_branches=tuple(deleted_branches),
        protected_reasons=tuple(protected_reasons),
        estimated_reclaim_mb=estimated_reclaim_mb,
        summary=summary,
        created_utc=_utc_now_iso(),
    )


__all__ = [
    "BranchGCPlan",
    "WorktreeLeakCandidate",
    "is_sniper_or_pool_worktree",
    "plan_branch_and_worktree_gc",
]
