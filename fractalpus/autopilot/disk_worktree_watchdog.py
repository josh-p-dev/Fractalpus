"""Proactive disk headroom and stale-merged-worktree watchdog (Epic #4082-C / #4164).

Pure-stdlib, Windows-headless (via ``windows_silent_subprocess_kwargs``), and
fail-closed: never removes the main worktree, dirty worktrees, unmerged
worktrees, protected branches, or active worktree paths, and never uses
``shutil.rmtree`` / ``rm -rf`` on git worktrees.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_MIN_AGE_SECONDS: float = 1800.0
_RETIRED_SHIFT_STATUSES: frozenset[str] = frozenset(
    {"retired", "archived", "completed", "closed", "done"}
)


def _normalize_path(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def collect_active_shift_worktree_info(
    repo_root: str | Path,
    shifts_dir: str | Path | None = None,
) -> tuple[set[str], set[str]]:
    """Collect normalized worktree paths and branch names from non-retired shift cards."""
    root = Path(repo_root).resolve()
    candidate_dirs: list[Path] = []
    if shifts_dir is not None:
        candidate_dirs.append(Path(shifts_dir).expanduser())
    default_shifts = root / ".ops" / "shifts"
    if default_shifts not in candidate_dirs:
        candidate_dirs.append(default_shifts)

    active_paths: set[str] = set()
    active_branches: set[str] = set()
    worktrees_root = root / ".worktrees"

    for sdir in candidate_dirs:
        if not sdir.is_dir():
            continue
        card_files: list[Path] = []
        try:
            for entry in sdir.iterdir():
                if entry.name == "archive":
                    continue
                if entry.is_file() and entry.suffix == ".json":
                    card_files.append(entry)
                elif entry.is_dir():
                    for card_name in ("card.json", "pcp_card.json"):
                        card_json = entry / card_name
                        if card_json.is_file():
                            card_files.append(card_json)
                            break
        except OSError:
            continue

        for card_path in card_files:
            try:
                data = json.loads(card_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            status = str(data.get("status") or "active").strip().lower()
            if status in _RETIRED_SHIFT_STATUSES:
                continue
            for key in ("worktree", "worktree_path", "workspace_root", "cwd", "workspace"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    active_paths.add(_normalize_path(val.strip()))
            slot = data.get("slot")
            if isinstance(slot, str) and slot.strip():
                slot_wt = worktrees_root / slot.strip()
                active_paths.add(_normalize_path(slot_wt))
            branch = data.get("branch")
            if isinstance(branch, str) and branch.strip():
                b = branch.strip()
                if b.startswith("refs/heads/"):
                    b = b[len("refs/heads/") :]
                active_branches.add(b)

    return active_paths, active_branches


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
    is_locked: bool = False
    age_seconds: float | None = None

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
        min_age_seconds: float = DEFAULT_MIN_AGE_SECONDS,
        shifts_dir: str | Path | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.warn_free_gb = float(warn_free_gb)
        self.critical_free_gb = float(critical_free_gb)
        self.protected_branches = frozenset(str(b).strip() for b in protected_branches if str(b).strip())
        self.active_worktree_paths = frozenset(
            _normalize_path(p) for p in active_worktree_paths if str(p).strip()
        )
        self.min_age_seconds = max(0.0, float(min_age_seconds))
        self.shifts_dir = Path(shifts_dir).expanduser() if shifts_dir is not None else None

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

    def _resolve_ref(self, ref: str) -> str:
        proc = self._run_git(["rev-parse", "--verify", ref])
        if proc.returncode != 0:
            return ""
        return proc.stdout.strip()

    def _worktree_age_seconds(self, wt_path: Path, now_ts: float) -> float:
        """Return seconds since the newest mtime of wt_path or wt_path/.git (fail-closed -> 0.0)."""
        newest_mtime: float | None = None
        for candidate in (wt_path, wt_path / ".git"):
            try:
                st = candidate.stat()
                if newest_mtime is None or st.st_mtime > newest_mtime:
                    newest_mtime = st.st_mtime
            except OSError:
                continue
        if newest_mtime is None:
            return 0.0
        return max(0.0, now_ts - newest_mtime)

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
            elif line == "locked" or line.startswith("locked "):
                current["locked"] = "1"
        if current:
            raw_entries.append(current)

        shift_active_paths, shift_active_branches = collect_active_shift_worktree_info(
            self.repo_root,
            shifts_dir=self.shifts_dir,
        )
        all_active_paths = self.active_worktree_paths | shift_active_paths
        base_head = self._resolve_ref(base_ref)
        now_ts = time.time()

        records: list[WorktreeRecord] = []
        for idx, entry in enumerate(raw_entries):
            wt_path_str = entry.get("path", "")
            if not wt_path_str:
                continue
            wt_path = Path(wt_path_str)
            head = entry.get("head", "")
            branch = entry.get("branch", "")
            is_main = idx == 0
            is_locked = entry.get("locked") == "1"
            exists = wt_path.exists()
            is_dirty = self._is_worktree_dirty(wt_path) if exists else False
            is_merged = self._is_commit_merged(head, base_ref)
            age_seconds = self._worktree_age_seconds(wt_path, now_ts) if exists else None

            protected_reason: str | None = None
            if is_main:
                protected_reason = "main_worktree"
            elif is_locked:
                protected_reason = "locked_worktree"
            elif branch and branch in self.protected_branches:
                protected_reason = f"protected_branch:{branch}"
            elif _normalize_path(wt_path_str) in all_active_paths or (
                branch and branch in shift_active_branches
            ):
                protected_reason = "active_worktree"
            elif not exists:
                protected_reason = "missing_directory"
            elif is_dirty:
                protected_reason = "dirty_worktree"
            elif not is_merged:
                protected_reason = "unmerged_worktree"
            elif (
                self.min_age_seconds > 0.0
                and age_seconds is not None
                and age_seconds < self.min_age_seconds
            ):
                protected_reason = "recent_worktree"
            elif branch and base_head and head == base_head:
                protected_reason = "fresh_branch_no_commits"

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
                    is_locked=is_locked,
                    age_seconds=age_seconds,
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
    "DEFAULT_MIN_AGE_SECONDS",
    "DiskHeadroomSnapshot",
    "DiskWorktreeWatchdog",
    "WatchdogSweepReceipt",
    "WorktreeRecord",
    "collect_active_shift_worktree_info",
]
