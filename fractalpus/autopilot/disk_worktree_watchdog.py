"""Proactive disk headroom and stale-merged-worktree watchdog (Epic #4082-C / #4164).

Pure-stdlib, Windows-headless (via ``windows_silent_subprocess_kwargs``), and
fail-closed: never removes the main worktree, dirty worktrees, unmerged
worktrees, protected branches, or active worktree paths, and never uses
``shutil.rmtree`` / ``rm -rf`` on git worktrees.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _normalize_path(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


@dataclass
class WorktreeRecord:
    """Snapshot of a single git worktree discovered via ``git worktree list``."""

    path: str
    head: str
    branch: str
    is_main: bool
    is_dirty: bool
    is_merged: bool
    exists: bool
    protected_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DiskHeadroomSnapshot:
    """Disk headroom measurement for the repository volume."""

    path: str
    free_gb: float
    total_gb: float
    used_percent: float
    status: str  # "green" | "warn" | "critical"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class WatchdogSweepReceipt:
    """Structured receipt returned by :meth:`DiskWorktreeWatchdog.sweep`."""

    disk: DiskHeadroomSnapshot
    total_worktrees: int
    stale_merged_candidates: list[str] = field(default_factory=list)
    removed_worktrees: list[str] = field(default_factory=list)
    pruned_metadata: bool = False
    skipped_protected: dict[str, str] = field(default_factory=dict)
    dry_run: bool = False
    reclaimed_count: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "disk": self.disk.to_dict(),
            "total_worktrees": self.total_worktrees,
            "stale_merged_candidates": list(self.stale_merged_candidates),
            "removed_worktrees": list(self.removed_worktrees),
            "pruned_metadata": self.pruned_metadata,
            "skipped_protected": dict(self.skipped_protected),
            "dry_run": self.dry_run,
            "reclaimed_count": self.reclaimed_count,
            "errors": list(self.errors),
        }


class DiskWorktreeWatchdog:
    """Monitor disk headroom and safely reclaim clean, merged stale git worktrees."""

    def __init__(
        self,
        repo_root: str | Path,
        *,
        warn_free_gb: float = 15.0,
        critical_free_gb: float = 5.0,
        protected_branches: Iterable[str] = ("main", "master"),
        active_worktree_paths: Iterable[str | Path] = (),
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.warn_free_gb = float(warn_free_gb)
        self.critical_free_gb = float(critical_free_gb)
        self.protected_branches = frozenset(str(b).strip() for b in protected_branches if str(b).strip())
        self.active_worktree_paths = frozenset(
            _normalize_path(p) for p in active_worktree_paths if str(p).strip()
        )

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd or self.repo_root),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )

    def check_disk_headroom(self) -> DiskHeadroomSnapshot:
        """Measure free disk space on the repository volume."""
        usage = shutil.disk_usage(self.repo_root)
        gib = float(1024**3)
        free_gb = round(usage.free / gib, 3)
        total_gb = round(usage.total / gib, 3)
        used_percent = (
            round(((usage.total - usage.free) / usage.total) * 100.0, 2)
            if usage.total > 0
            else 0.0
        )
        if free_gb <= self.critical_free_gb:
            status = "critical"
        elif free_gb <= self.warn_free_gb:
            status = "warn"
        else:
            status = "green"
        return DiskHeadroomSnapshot(
            path=str(self.repo_root),
            free_gb=free_gb,
            total_gb=total_gb,
            used_percent=used_percent,
            status=status,
        )

    def _is_worktree_dirty(self, wt_path: Path) -> bool:
        if not wt_path.exists():
            return False
        proc = self._run_git(["status", "--porcelain"], cwd=wt_path)
        if proc.returncode != 0:
            # Fail closed: if git status fails, treat worktree as dirty so it is not removed.
            return True
        return bool(proc.stdout.strip())

    def _is_commit_merged(self, head: str, base_ref: str) -> bool:
        if not head:
            return False
        proc = self._run_git(["merge-base", "--is-ancestor", head, base_ref])
        return proc.returncode == 0

    def list_worktrees(self, *, base_ref: str = "HEAD") -> list[WorktreeRecord]:
        """Parse ``git worktree list --porcelain`` and classify each worktree."""
        proc = self._run_git(["worktree", "list", "--porcelain"])
        if proc.returncode != 0:
            return []

        raw_entries: list[dict[str, str]] = []
        current: dict[str, str] = {}
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                if current:
                    raw_entries.append(current)
                    current = {}
                continue
            if line.startswith("worktree "):
                if current:
                    raw_entries.append(current)
                    current = {}
                current["path"] = line[len("worktree ") :].strip()
            elif line.startswith("HEAD "):
                current["head"] = line[len("HEAD ") :].strip()
            elif line.startswith("branch "):
                ref = line[len("branch ") :].strip()
                if ref.startswith("refs/heads/"):
                    ref = ref[len("refs/heads/") :]
                current["branch"] = ref
            elif line == "detached":
                current["branch"] = ""
        if current:
            raw_entries.append(current)

        records: list[WorktreeRecord] = []
        for idx, entry in enumerate(raw_entries):
            wt_path_str = entry.get("path", "")
            if not wt_path_str:
                continue
            wt_path = Path(wt_path_str)
            head = entry.get("head", "")
            branch = entry.get("branch", "")
            is_main = idx == 0
            exists = wt_path.exists()
            is_dirty = self._is_worktree_dirty(wt_path) if exists else False
            is_merged = self._is_commit_merged(head, base_ref)

            protected_reason: str | None = None
            if is_main:
                protected_reason = "main_worktree"
            elif branch and branch in self.protected_branches:
                protected_reason = f"protected_branch:{branch}"
            elif _normalize_path(wt_path_str) in self.active_worktree_paths:
                protected_reason = "active_worktree"
            elif not exists:
                protected_reason = "missing_directory"
            elif is_dirty:
                protected_reason = "dirty_worktree"
            elif not is_merged:
                protected_reason = "unmerged_worktree"

            records.append(
                WorktreeRecord(
                    path=wt_path_str,
                    head=head,
                    branch=branch,
                    is_main=is_main,
                    is_dirty=is_dirty,
                    is_merged=is_merged,
                    exists=exists,
                    protected_reason=protected_reason,
                )
            )
        return records

    def sweep(
        self,
        *,
        dry_run: bool = False,
        base_ref: str = "HEAD",
    ) -> WatchdogSweepReceipt:
        """Reclaim clean, already-merged stale worktrees via ``git worktree remove``."""
        disk = self.check_disk_headroom()
        records = self.list_worktrees(base_ref=base_ref)

        stale_candidates: list[str] = []
        removed: list[str] = []
        skipped_protected: dict[str, str] = {}
        errors: list[str] = []
        has_missing = False

        for rec in records:
            if not rec.exists:
                has_missing = True
            if rec.protected_reason is not None:
                skipped_protected[rec.path] = rec.protected_reason
                continue
            stale_candidates.append(rec.path)

        pruned_metadata = False
        if not dry_run:
            for wt_path in stale_candidates:
                proc = self._run_git(["worktree", "remove", wt_path])
                if proc.returncode == 0:
                    removed.append(wt_path)
                else:
                    detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
                    errors.append(f"remove failed for {wt_path}: {detail}")

            if has_missing or removed:
                prune_proc = self._run_git(["worktree", "prune"])
                if prune_proc.returncode == 0:
                    pruned_metadata = True
                else:
                    detail = (
                        prune_proc.stderr or prune_proc.stdout or f"exit {prune_proc.returncode}"
                    ).strip()
                    errors.append(f"worktree prune failed: {detail}")

        return WatchdogSweepReceipt(
            disk=disk,
            total_worktrees=len(records),
            stale_merged_candidates=stale_candidates,
            removed_worktrees=removed,
            pruned_metadata=pruned_metadata,
            skipped_protected=skipped_protected,
            dry_run=dry_run,
            reclaimed_count=len(removed),
            errors=errors,
        )


__all__ = [
    "DiskHeadroomSnapshot",
    "DiskWorktreeWatchdog",
    "WatchdogSweepReceipt",
    "WorktreeRecord",
]
