"""Proactive disk headroom and stale-merged-worktree watchdog (Epic #4082-C / #4164).

Pure-stdlib, Windows-headless (via ``windows_silent_subprocess_kwargs``), and
fail-closed: never removes the main worktree, dirty worktrees, unmerged
worktrees, protected branches, or active worktree paths, and never uses
``shutil.rmtree`` / ``rm -rf`` on git worktrees.
"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.journal_compactor import (
    CompactionReceipt,
    LockContentionSample,
    compact_jsonl_journal,
    summarize_lock_contention,
)
from fractalpus.autopilot.lease_aware_worktree_sweeper import (
    LeaseAwareSweepReceipt,
    sweep_stale_and_locked_worktrees,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    from fractalpus.autopilot.heartbeat_cells.fast_ticks import (
        fast_disk_worktree_check,
    )
except ImportError:  # pragma: no cover - fail-open if fast_ticks unavailable
    fast_disk_worktree_check = None  # type: ignore[assignment]

DEFAULT_MIN_AGE_SECONDS: float = 1800.0
DEFAULT_SCAN_DEADLINE_SECONDS: float = 4.0
DEFAULT_PER_GIT_TIMEOUT_SECONDS: float = 3.0
_RETIRED_SHIFT_STATUSES: frozenset[str] = frozenset(
    {"retired", "archived", "completed", "closed", "done"}
)
_SAFE_EPHEMERAL_FILENAMES: frozenset[str] = frozenset(
    {"DONE.json", "deliverable.md", "SHIFT_HANDOFF.md", "SHIFT_HANDOFF.json"}
)
_SAFE_EPHEMERAL_DIRS: frozenset[str] = frozenset(
    {".ops", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
)
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCK_STATE = threading.local()
_LOCK_CONTENTION_GUARD = threading.Lock()
_LOCK_CONTENTION_SAMPLES: list[LockContentionSample] = []


def _record_lock_contention_sample(
    lock_name: str,
    *,
    wait_ms: float,
    acquired: bool,
    timed_out: bool,
) -> None:
    sample = LockContentionSample(
        lock_name=lock_name,
        wait_ms=wait_ms,
        acquired=acquired,
        timed_out=timed_out,
    )
    with _LOCK_CONTENTION_GUARD:
        _LOCK_CONTENTION_SAMPLES.append(sample)


def get_lock_contention_summary() -> dict[str, Any]:
    """Return aggregated cross-OS contention telemetry for ``worktree_claim_lock``."""
    with _LOCK_CONTENTION_GUARD:
        snapshot = list(_LOCK_CONTENTION_SAMPLES)
    return summarize_lock_contention(snapshot)


def reset_lock_contention_samples() -> None:
    """Clear recorded ``worktree_claim_lock`` contention samples."""
    with _LOCK_CONTENTION_GUARD:
        _LOCK_CONTENTION_SAMPLES.clear()


def _require_non_negative_finite(value: Any, name: str) -> float:
    """Validate that *value* is a finite non-negative int/float (never bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite non-negative number, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return fval


def _normalize_path(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _is_safe_ephemeral_worktree_path(rel_path: str) -> bool:
    """Return True iff *rel_path* is a safe ephemeral untracked worktree artifact."""
    cleaned = rel_path.strip().strip('"').replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    if not cleaned:
        return False
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p == ".." for p in parts):
        return False
    if len(parts) == 1 and parts[0] in _SAFE_EPHEMERAL_FILENAMES:
        return True
    if parts[0] == ".ops":
        return True
    return any(part in _SAFE_EPHEMERAL_DIRS for part in parts)


def _classify_worktree_status(status_output: str) -> str:
    """Classify ``git status --porcelain`` output as clean, ephemeral_only, or dirty."""
    non_empty_lines = [
        line for line in (raw.rstrip("\r\n") for raw in status_output.splitlines()) if line
    ]
    if not non_empty_lines:
        return "clean"
    for line in non_empty_lines:
        if len(line) < 4 or line[:2] != "??":
            return "dirty"
        rel_path = line[3:]
        if not _is_safe_ephemeral_worktree_path(rel_path):
            return "dirty"
    return "ephemeral_only"


def _get_thread_lock(key: str) -> threading.RLock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def worktree_claim_lock(
    repo_root: str | Path,
    *,
    timeout_seconds: float = 10.0,
) -> Iterator[None]:
    """Acquire a re-entrant in-process + interprocess lock for worktree claim/removal."""
    timeout = _require_non_negative_finite(timeout_seconds, "timeout_seconds")
    root = Path(repo_root).resolve()
    lock_path = root / ".ops" / "locks" / "worktree_watchdog.lock"
    key = _normalize_path(lock_path)
    rlock = _get_thread_lock(key)

    with rlock:
        depths: dict[str, int] | None = getattr(_THREAD_LOCK_STATE, "depths", None)
        if depths is None:
            depths = {}
            _THREAD_LOCK_STATE.depths = depths
        current_depth = depths.get(key, 0)
        if current_depth > 0:
            depths[key] = current_depth + 1
            try:
                yield
            finally:
                depths[key] = current_depth
            return

        fh = None
        locked_os = False
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(lock_path, "a+b")  # noqa: SIM115 - held across contextmanager yield
        except OSError:
            fh = None

        if fh is not None:
            wait_start = time.monotonic()
            deadline = wait_start + timeout
            try:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"0")
                    fh.flush()
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt

                    while True:
                        try:
                            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                            locked_os = True
                            _record_lock_contention_sample(
                                str(lock_path),
                                wait_ms=(time.monotonic() - wait_start) * 1000.0,
                                acquired=True,
                                timed_out=False,
                            )
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                _record_lock_contention_sample(
                                    str(lock_path),
                                    wait_ms=(time.monotonic() - wait_start) * 1000.0,
                                    acquired=False,
                                    timed_out=True,
                                )
                                raise TimeoutError(
                                    f"Timed out acquiring worktree claim lock: {lock_path}"
                                )
                            time.sleep(0.02)
                else:
                    import fcntl

                    while True:
                        try:
                            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            locked_os = True
                            _record_lock_contention_sample(
                                str(lock_path),
                                wait_ms=(time.monotonic() - wait_start) * 1000.0,
                                acquired=True,
                                timed_out=False,
                            )
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                _record_lock_contention_sample(
                                    str(lock_path),
                                    wait_ms=(time.monotonic() - wait_start) * 1000.0,
                                    acquired=False,
                                    timed_out=True,
                                )
                                raise TimeoutError(
                                    f"Timed out acquiring worktree claim lock: {lock_path}"
                                )
                            time.sleep(0.02)
            except BaseException:
                if locked_os:
                    try:
                        fh.seek(0)
                        if os.name == "nt":
                            import msvcrt

                            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                fh.close()
                raise

        depths[key] = 1
        try:
            yield
        finally:
            depths.pop(key, None)
            if fh is not None:
                if locked_os:
                    try:
                        fh.seek(0)
                        if os.name == "nt":
                            import msvcrt

                            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    fh.close()
                except OSError:
                    pass


def _extract_shift_card_paths_and_branch(
    data: dict[str, Any],
    worktrees_root: Path,
) -> tuple[set[str], set[str]]:
    paths: set[str] = set()
    branches: set[str] = set()
    for key in ("worktree", "worktree_path", "workspace_root", "cwd", "workspace"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            paths.add(_normalize_path(val.strip()))
    slot = data.get("slot")
    if isinstance(slot, str) and slot.strip():
        slot_wt = worktrees_root / slot.strip()
        paths.add(_normalize_path(slot_wt))
    branch = data.get("branch")
    if isinstance(branch, str) and branch.strip():
        b = branch.strip().removeprefix("refs/heads/")
        branches.add(b)
    return paths, branches


def _collect_shift_worktree_sets(
    repo_root: str | Path,
    shifts_dir: str | Path | None = None,
    *,
    raise_on_error: bool = False,
) -> tuple[set[str], set[str], set[str], set[str]]:
    """Collect active and retired shift worktree paths and branch names.

    Active paths/branches always take precedence over retired ones.
    """
    root = Path(repo_root).resolve()
    candidate_dirs: list[Path] = []
    seen_dirs: set[str] = set()

    def _add_candidate_dir(path: Path) -> None:
        norm = _normalize_path(path)
        if norm not in seen_dirs:
            seen_dirs.add(norm)
            candidate_dirs.append(path)

    if shifts_dir is not None:
        _add_candidate_dir(Path(shifts_dir).expanduser())
    else:
        try:
            from fractalpus.autopilot.heartbeat_supervisor import (
                resolve_default_shifts_dir,
            )

            _add_candidate_dir(Path(resolve_default_shifts_dir(root)))
        except Exception:
            if raise_on_error:
                raise
    _add_candidate_dir(root / ".ops" / "shifts")

    active_paths: set[str] = set()
    active_branches: set[str] = set()
    retired_paths: set[str] = set()
    retired_branches: set[str] = set()
    worktrees_root = root / ".worktrees"

    for sdir in candidate_dirs:
        if not sdir.is_dir():
            continue
        card_entries: list[tuple[Path, bool]] = []
        try:
            for entry in sdir.iterdir():
                if entry.name == "archive" and entry.is_dir():
                    try:
                        for archived_entry in entry.iterdir():
                            if archived_entry.is_file() and archived_entry.suffix == ".json":
                                card_entries.append((archived_entry, True))
                            elif archived_entry.is_dir():
                                for card_name in ("card.json", "pcp_card.json"):
                                    card_json = archived_entry / card_name
                                    if card_json.is_file():
                                        card_entries.append((card_json, True))
                                        break
                    except OSError:
                        if raise_on_error:
                            raise
                        continue
                elif entry.name == "archive":
                    continue
                elif entry.name == "active" and entry.is_dir():
                    try:
                        for active_entry in entry.iterdir():
                            if active_entry.is_file() and active_entry.suffix == ".json":
                                card_entries.append((active_entry, False))
                    except OSError:
                        if raise_on_error:
                            raise
                        continue
                elif entry.is_file() and entry.suffix == ".json":
                    card_entries.append((entry, False))
                elif entry.is_dir() and entry.name not in {"archive", "active"}:
                    for card_name in ("card.json", "pcp_card.json"):
                        card_json = entry / card_name
                        if card_json.is_file():
                            card_entries.append((card_json, False))
                            break
        except OSError:
            if raise_on_error:
                raise
            continue

        for card_path, in_archive in card_entries:
            try:
                data = json.loads(card_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError, TypeError):
                if raise_on_error:
                    raise
                continue
            if not isinstance(data, dict):
                if raise_on_error:
                    raise ValueError(f"Shift card must be a JSON object: {card_path}")
                continue
            status = str(data.get("status") or "active").strip().lower()
            is_retired = (
                in_archive
                or data.get("retired") is True
                or data.get("active") is False
                or status in _RETIRED_SHIFT_STATUSES
            )
            paths, branches = _extract_shift_card_paths_and_branch(data, worktrees_root)
            if is_retired:
                retired_paths.update(paths)
                retired_branches.update(branches)
            else:
                active_paths.update(paths)
                active_branches.update(branches)

    retired_paths -= active_paths
    retired_branches -= active_branches
    return active_paths, active_branches, retired_paths, retired_branches


def collect_active_shift_worktree_info(
    repo_root: str | Path,
    shifts_dir: str | Path | None = None,
    *,
    raise_on_error: bool = False,
) -> tuple[set[str], set[str]]:
    """Collect normalized worktree paths and branch names from non-retired shift cards."""
    active_paths, active_branches, _retired_paths, _retired_branches = _collect_shift_worktree_sets(
        repo_root,
        shifts_dir=shifts_dir,
        raise_on_error=raise_on_error,
    )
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
    ephemeral_only_dirty: bool = False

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


_RELEASE_BRANCH_PREFIXES: tuple[str, ...] = ("release/", "rel/", "release-", "rel-")
_RELEASE_DIR_PREFIXES: tuple[str, ...] = ("release", "rel-")


def _is_release_worktree(path_str: str, branch: str) -> bool:
    """Return True iff *branch* or *path_str* basename identifies a release worktree."""
    branch_lower = branch.strip().removeprefix("refs/heads/").lower()
    if branch_lower and branch_lower.startswith(_RELEASE_BRANCH_PREFIXES):
        return True
    basename_lower = Path(path_str).name.lower() if path_str else ""
    return bool(basename_lower and basename_lower.startswith(_RELEASE_DIR_PREFIXES))


@dataclass
class PruneReceipt:
    """Structured receipt returned by :meth:`DiskWorktreeWatchdog.prune_merged_branches_and_release_worktrees`."""

    pruned_branches: list[str] = field(default_factory=list)
    pruned_release_worktrees: list[str] = field(default_factory=list)
    skipped_branches: dict[str, str] = field(default_factory=dict)
    skipped_worktrees: dict[str, str] = field(default_factory=dict)
    dry_run: bool = False
    base_ref: str = ""
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pruned_branches": list(self.pruned_branches),
            "pruned_release_worktrees": list(self.pruned_release_worktrees),
            "skipped_branches": dict(self.skipped_branches),
            "skipped_worktrees": dict(self.skipped_worktrees),
            "dry_run": self.dry_run,
            "base_ref": self.base_ref,
            "timestamp": self.timestamp,
            "errors": list(self.errors),
        }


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
        self.warn_free_gb = _require_non_negative_finite(warn_free_gb, "warn_free_gb")
        self.critical_free_gb = _require_non_negative_finite(
            critical_free_gb, "critical_free_gb"
        )
        self.protected_branches = frozenset(str(b).strip() for b in protected_branches if str(b).strip())
        self.active_worktree_paths = frozenset(
            _normalize_path(p) for p in active_worktree_paths if str(p).strip()
        )
        self.min_age_seconds = _require_non_negative_finite(
            min_age_seconds, "min_age_seconds"
        )
        self.shifts_dir = Path(shifts_dir).expanduser() if shifts_dir is not None else None
        self._dirty_status_cache: dict[tuple[str, int, int], str] = {}

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        cmd = ["git", *args]
        try:
            return subprocess.run(
                cmd,
                cwd=str(cwd or self.repo_root),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=124,
                stdout="",
                stderr=f"git timed out after {timeout}s",
            )
        except OSError as exc:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=127,
                stdout="",
                stderr=f"git execution failed: {exc}",
            )

    def check_disk_headroom(self) -> DiskHeadroomSnapshot:
        """Measure free disk space on the repository volume (fail-closed on OS error)."""
        try:
            usage = shutil.disk_usage(self.repo_root)
        except OSError:
            return DiskHeadroomSnapshot(
                path=str(self.repo_root),
                free_gb=0.0,
                total_gb=0.0,
                used_percent=100.0,
                status="critical",
            )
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

    def _dirty_cache_key(self, wt_path: Path) -> tuple[str, int, int] | None:
        try:
            dir_mtime_ns = wt_path.stat().st_mtime_ns
        except OSError:
            return None
        try:
            git_mtime_ns = (wt_path / ".git").stat().st_mtime_ns
        except OSError:
            git_mtime_ns = -1
        return (_normalize_path(wt_path), dir_mtime_ns, git_mtime_ns)

    def _classify_worktree_dirty(
        self,
        wt_path: Path,
        *,
        timeout: float = 30.0,
        use_cache: bool = False,
    ) -> str:
        if not wt_path.exists():
            return "clean"
        cache_key = self._dirty_cache_key(wt_path) if use_cache else None
        if cache_key is not None and cache_key in self._dirty_status_cache:
            return self._dirty_status_cache[cache_key]
        proc = self._run_git(["status", "--porcelain"], cwd=wt_path, timeout=timeout)
        if proc.returncode != 0:
            # Fail closed: if git status fails, treat worktree as dirty so it is not removed.
            return "dirty"
        status = _classify_worktree_status(proc.stdout)
        if cache_key is not None:
            self._dirty_status_cache[cache_key] = status
        return status

    def _is_worktree_dirty(self, wt_path: Path) -> bool:
        return self._classify_worktree_dirty(wt_path) == "dirty"

    def _is_commit_merged(
        self,
        head: str,
        base_ref: str,
        *,
        timeout: float = 30.0,
    ) -> bool:
        if not head:
            return False
        proc = self._run_git(
            ["merge-base", "--is-ancestor", head, base_ref],
            timeout=timeout,
        )
        return proc.returncode == 0

    def _resolve_ref(self, ref: str, *, timeout: float = 30.0) -> str:
        proc = self._run_git(["rev-parse", "--verify", ref], timeout=timeout)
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

    def list_worktrees(
        self,
        *,
        base_ref: str = "HEAD",
        scan_deadline_seconds: float | None = DEFAULT_SCAN_DEADLINE_SECONDS,
    ) -> list[WorktreeRecord]:
        """Parse ``git worktree list --porcelain`` and classify each worktree.

        Uses O(active) cheap local short-circuits before spawning per-worktree
        ``git`` subprocesses, memoizes ``merge-base`` lookups by HEAD SHA, and
        fails closed (``scan_budget_deferred``) if *scan_deadline_seconds* expires
        so large worktree directories never trigger 30s tick timeouts or 60s
        lease-eviction storms.
        """
        deadline = (
            time.monotonic() + max(0.0, float(scan_deadline_seconds))
            if scan_deadline_seconds is not None
            else None
        )

        def _budget_timeout() -> float:
            if deadline is None:
                return 30.0
            return min(DEFAULT_PER_GIT_TIMEOUT_SECONDS, max(0.1, deadline - time.monotonic()))

        proc = self._run_git(["worktree", "list", "--porcelain"], timeout=_budget_timeout())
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
                ref = ref.removeprefix("refs/heads/")
                current["branch"] = ref
            elif line == "detached":
                current["branch"] = ""
            elif line == "locked" or line.startswith("locked "):
                current["locked"] = "1"
        if current:
            raw_entries.append(current)

        ownership_error = False
        try:
            (
                shift_active_paths,
                shift_active_branches,
                shift_retired_paths,
                shift_retired_branches,
            ) = _collect_shift_worktree_sets(
                self.repo_root,
                shifts_dir=self.shifts_dir,
                raise_on_error=True,
            )
        except Exception:  # noqa: BLE001 - fail-closed on ownership discovery error
            ownership_error = True
            shift_active_paths = set()
            shift_active_branches = set()
            shift_retired_paths = set()
            shift_retired_branches = set()
        all_active_paths = self.active_worktree_paths | shift_active_paths
        base_head = self._resolve_ref(base_ref, timeout=_budget_timeout())
        now_ts = time.time()
        merged_cache: dict[str, bool] = {}

        records: list[WorktreeRecord] = []
        for idx, entry in enumerate(raw_entries):
            wt_path_str = entry.get("path", "")
            if not wt_path_str:
                continue
            wt_path = Path(wt_path_str)
            norm_wt_path = _normalize_path(wt_path_str)
            head = entry.get("head", "")
            branch = entry.get("branch", "")
            is_main = idx == 0
            is_locked = entry.get("locked") == "1"
            exists = wt_path.exists()
            is_active = norm_wt_path in all_active_paths or (
                bool(branch) and branch in shift_active_branches
            )
            is_retired_shift = (not is_active) and (
                norm_wt_path in shift_retired_paths
                or (bool(branch) and branch in shift_retired_branches)
            )
            age_seconds = self._worktree_age_seconds(wt_path, now_ts) if exists else None

            protected_reason: str | None = None
            is_dirty = False
            ephemeral_only_dirty = False
            is_merged = False

            if is_main:
                protected_reason = "main_worktree"
            elif ownership_error:
                protected_reason = "ownership_discovery_failed"
            elif is_locked:
                protected_reason = "locked_worktree"
            elif branch and branch in self.protected_branches:
                protected_reason = f"protected_branch:{branch}"
            elif is_active:
                protected_reason = "active_worktree"
            elif not exists:
                protected_reason = "missing_directory"
            elif (
                not is_retired_shift
                and self.min_age_seconds > 0.0
                and age_seconds is not None
                and age_seconds < self.min_age_seconds
            ):
                protected_reason = "recent_worktree"
            elif branch and base_head and head == base_head:
                protected_reason = "fresh_branch_no_commits"
            elif deadline is not None and time.monotonic() >= deadline:
                # Fail-closed: defer remaining uninspected worktrees instead of
                # stalling past the repo tick timeout and triggering eviction storms.
                protected_reason = "scan_budget_deferred"
            else:
                dirty_state = self._classify_worktree_dirty(
                    wt_path,
                    timeout=_budget_timeout(),
                    use_cache=True,
                )
                is_dirty = dirty_state == "dirty"
                ephemeral_only_dirty = dirty_state == "ephemeral_only"
                if is_dirty:
                    protected_reason = "dirty_worktree"
                else:
                    if head in merged_cache:
                        is_merged = merged_cache[head]
                    else:
                        is_merged = self._is_commit_merged(
                            head,
                            base_ref,
                            timeout=_budget_timeout(),
                        )
                        if head:
                            merged_cache[head] = is_merged
                    if not is_merged:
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
                    is_locked=is_locked,
                    age_seconds=age_seconds,
                    ephemeral_only_dirty=ephemeral_only_dirty,
                )
            )
        return records

    def _reverify_candidate_worktree(
        self,
        wt_path: str,
        *,
        base_ref: str,
        active_paths: set[str],
        active_branches: set[str],
        base_head: str,
    ) -> tuple[str | None, bool]:
        """Lightweight single-worktree re-check before removal (avoids O(N^2) re-listing)."""
        wt = Path(wt_path)
        if not wt.exists():
            return ("worktree_disappeared", False)

        norm_wt = _normalize_path(wt_path)
        all_active_paths = self.active_worktree_paths | active_paths
        if norm_wt in all_active_paths:
            return ("active_worktree", False)

        branch_proc = self._run_git(["symbolic-ref", "--short", "HEAD"], cwd=wt)
        branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
        if branch and branch in self.protected_branches:
            return (f"protected_branch:{branch}", False)
        if branch and branch in active_branches:
            return ("active_worktree", False)

        dirty_state = self._classify_worktree_dirty(wt)
        if dirty_state == "dirty":
            return ("dirty_worktree", False)
        ephemeral_only_dirty = dirty_state == "ephemeral_only"

        head_proc = self._run_git(["rev-parse", "--verify", "HEAD"], cwd=wt)
        head = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
        if not self._is_commit_merged(head, base_ref):
            return ("unmerged_worktree", ephemeral_only_dirty)
        if branch and base_head and head == base_head:
            return ("fresh_branch_no_commits", ephemeral_only_dirty)

        return (None, ephemeral_only_dirty)

    def sweep(
        self,
        *,
        dry_run: bool = False,
        base_ref: str = "HEAD",
        scan_deadline_seconds: float | None = DEFAULT_SCAN_DEADLINE_SECONDS,
    ) -> WatchdogSweepReceipt:
        """Reclaim clean, already-merged stale worktrees via ``git worktree remove``."""
        disk = self.check_disk_headroom()
        records = self.list_worktrees(
            base_ref=base_ref,
            scan_deadline_seconds=scan_deadline_seconds,
        )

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

        # Safety prefilter reinforcing [scar-03ad243f92ec]: strictly preserve active/dirty/locked.
        if fast_disk_worktree_check is not None and stale_candidates:
            try:
                fast_payload = [
                    {
                        "path": rec.path,
                        "active": rec.protected_reason == "active_worktree",
                        "dirty": rec.is_dirty,
                        "locked": rec.is_locked,
                        "pr_merged": rec.is_merged,
                        "age_hours": (
                            max(24.0, (rec.age_seconds or 0.0) / 3600.0)
                            if rec.protected_reason is None
                            else (rec.age_seconds or 0.0) / 3600.0
                        ),
                    }
                    for rec in records
                ]
                fast_res = fast_disk_worktree_check(
                    free_gb=disk.free_gb,
                    worktrees=fast_payload,
                    min_free_gb=self.warn_free_gb,
                )
                preserved = set(fast_res.get("preserve_paths") or ())
                if preserved:
                    filtered_candidates: list[str] = []
                    for wt_path in stale_candidates:
                        if wt_path in preserved:
                            skipped_protected[wt_path] = "fast_tick_preserved"
                        else:
                            filtered_candidates.append(wt_path)
                    stale_candidates = filtered_candidates
            except Exception as exc:  # noqa: BLE001 - fail-open on fast_tick prefilter
                logging.getLogger(__name__).debug("fast_disk_worktree_check skipped: %s", exc)

        pruned_metadata = False
        if not dry_run:
            base_head = self._resolve_ref(base_ref) if stale_candidates else ""
            for wt_path in stale_candidates:
                try:
                    with worktree_claim_lock(self.repo_root):
                        try:
                            active_paths, active_branches = collect_active_shift_worktree_info(
                                self.repo_root,
                                shifts_dir=self.shifts_dir,
                                raise_on_error=True,
                            )
                        except Exception as exc:  # noqa: BLE001 - fail-closed before removal
                            errors.append(
                                f"ownership discovery failed before removing {wt_path}: {exc}"
                            )
                            skipped_protected[wt_path] = "ownership_discovery_failed"
                            continue

                        protected_reason, ephemeral_only_dirty = (
                            self._reverify_candidate_worktree(
                                wt_path,
                                base_ref=base_ref,
                                active_paths=active_paths,
                                active_branches=active_branches,
                                base_head=base_head,
                            )
                        )
                        if protected_reason is not None:
                            skipped_protected[wt_path] = protected_reason
                            continue

                        remove_args = (
                            ["worktree", "remove", "--force", wt_path]
                            if ephemeral_only_dirty
                            else ["worktree", "remove", wt_path]
                        )
                        proc = self._run_git(remove_args)
                        if proc.returncode == 0:
                            removed.append(wt_path)
                        else:
                            detail = (
                                proc.stderr or proc.stdout or f"exit {proc.returncode}"
                            ).strip()
                            errors.append(f"remove failed for {wt_path}: {detail}")
                except (TimeoutError, OSError) as exc:
                    errors.append(f"claim lock failed for {wt_path}: {exc}")
                    skipped_protected[wt_path] = "claim_lock_unavailable"

            if has_missing or removed:
                prune_proc = self._run_git(["worktree", "prune"])
                if prune_proc.returncode == 0:
                    pruned_metadata = True
                else:
                    detail = (
                        prune_proc.stderr or prune_proc.stdout or f"exit {prune_proc.returncode}"
                    ).strip()
                    errors.append(f"worktree prune failed: {detail}")

        # Delegate expired-lease locked & stale pool/* / sniper/* reclamation.
        try:
            lease_receipt = self.sweep_lease_aware(
                base_ref=base_ref,
                dry_run=dry_run,
            )
            for wt_path in lease_receipt.removed_worktrees:
                if wt_path not in removed:
                    removed.append(wt_path)
            if lease_receipt.pruned_metadata:
                pruned_metadata = True
            errors.extend(lease_receipt.errors)
        except Exception as exc:  # noqa: BLE001 - fail-open on lease-aware pass
            logging.getLogger(__name__).debug("sweep_lease_aware skipped: %s", exc)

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

    def _resolve_base_ref(self, requested_ref: str) -> str:
        """Resolve *requested_ref* with fallbacks: origin/main, main, master, HEAD."""
        candidates = [requested_ref, "origin/main", "main", "master", "HEAD"]
        seen: set[str] = set()
        for candidate in candidates:
            ref = candidate.strip()
            if not ref or ref in seen:
                continue
            seen.add(ref)
            if self._resolve_ref(ref):
                return ref
        return ""

    def prune_merged_branches_and_release_worktrees(
        self,
        *,
        dry_run: bool = False,
        base_ref: str = "main",
        protected_branches: Iterable[str] | None = None,
    ) -> PruneReceipt:
        """Safely prune stale merged release worktrees and already-merged local branches.

        - Release worktrees are removed only via ``git worktree remove`` (never
          ``shutil.rmtree`` / ``rm -rf``).
        - Merged local branches are removed only via ``git branch -d`` (never ``-D``).
        - Fails closed on ownership discovery errors, dirty/git-status failures,
          unmerged commits, locked worktrees, active shift cards, and protected branches.
        """
        ts = datetime.now(timezone.utc).isoformat()
        resolved_base = self._resolve_base_ref(base_ref)
        if not resolved_base:
            return PruneReceipt(
                dry_run=dry_run,
                base_ref=base_ref,
                timestamp=ts,
                errors=[f"could not resolve base_ref: {base_ref}"],
            )

        effective_protected = set(self.protected_branches) | {"main", "master"}
        if protected_branches is not None:
            effective_protected |= {
                str(b).strip().removeprefix("refs/heads/")
                for b in protected_branches
                if str(b).strip()
            }

        pruned_release_worktrees: list[str] = []
        pruned_branches: list[str] = []
        skipped_worktrees: dict[str, str] = {}
        skipped_branches: dict[str, str] = {}
        errors: list[str] = []

        # Fail-closed ownership discovery.
        try:
            active_paths, active_branches = collect_active_shift_worktree_info(
                self.repo_root,
                shifts_dir=self.shifts_dir,
                raise_on_error=True,
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed on ownership discovery error
            return PruneReceipt(
                dry_run=dry_run,
                base_ref=resolved_base,
                timestamp=ts,
                errors=[f"ownership discovery failed: {exc}"],
            )
        all_active_paths = self.active_worktree_paths | active_paths

        # Phase 1: Parse worktrees and prune stale merged linked release worktrees.
        wt_proc = self._run_git(["worktree", "list", "--porcelain"])
        if wt_proc.returncode != 0:
            detail = (wt_proc.stderr or wt_proc.stdout or f"exit {wt_proc.returncode}").strip()
            errors.append(f"worktree list failed: {detail}")
            return PruneReceipt(
                dry_run=dry_run,
                base_ref=resolved_base,
                timestamp=ts,
                errors=errors,
            )

        raw_entries: list[dict[str, str]] = []
        current: dict[str, str] = {}
        for raw_line in wt_proc.stdout.splitlines():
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
                current["branch"] = line[len("branch ") :].strip().removeprefix("refs/heads/")
            elif line == "detached":
                current["branch"] = ""
            elif line == "locked" or line.startswith("locked "):
                current["locked"] = "1"
        if current:
            raw_entries.append(current)

        checked_out_branches: set[str] = set()
        for idx, entry in enumerate(raw_entries):
            wt_path_str = entry.get("path", "")
            branch = entry.get("branch", "")
            if branch:
                checked_out_branches.add(branch)
            if not wt_path_str:
                continue

            if idx == 0:
                skipped_worktrees[wt_path_str] = "main_worktree"
                continue
            if not _is_release_worktree(wt_path_str, branch):
                continue

            wt_path = Path(wt_path_str)
            norm_wt_path = _normalize_path(wt_path_str)
            head = entry.get("head", "")
            is_locked = entry.get("locked") == "1"

            if is_locked:
                skipped_worktrees[wt_path_str] = "locked_worktree"
                continue
            if branch and branch in effective_protected:
                skipped_worktrees[wt_path_str] = f"protected_branch:{branch}"
                continue
            if norm_wt_path in all_active_paths or (branch and branch in active_branches):
                skipped_worktrees[wt_path_str] = "active_worktree"
                continue
            if not wt_path.exists():
                skipped_worktrees[wt_path_str] = "missing_directory"
                continue

            dirty_state = self._classify_worktree_dirty(wt_path)
            if dirty_state == "dirty":
                skipped_worktrees[wt_path_str] = "dirty_worktree"
                continue
            ephemeral_only_dirty = dirty_state == "ephemeral_only"

            if not self._is_commit_merged(head, resolved_base):
                skipped_worktrees[wt_path_str] = "unmerged_worktree"
                continue

            if dry_run:
                pruned_release_worktrees.append(wt_path_str)
                if branch:
                    checked_out_branches.discard(branch)
                continue

            try:
                with worktree_claim_lock(self.repo_root):
                    remove_args = (
                        ["worktree", "remove", "--force", wt_path_str]
                        if ephemeral_only_dirty
                        else ["worktree", "remove", wt_path_str]
                    )
                    rm_proc = self._run_git(remove_args)
                    if rm_proc.returncode == 0:
                        pruned_release_worktrees.append(wt_path_str)
                        if branch:
                            checked_out_branches.discard(branch)
                    else:
                        detail = (
                            rm_proc.stderr or rm_proc.stdout or f"exit {rm_proc.returncode}"
                        ).strip()
                        errors.append(f"worktree remove failed for {wt_path_str}: {detail}")
                        skipped_worktrees[wt_path_str] = "remove_failed"
            except (TimeoutError, OSError) as exc:
                errors.append(f"claim lock failed for {wt_path_str}: {exc}")
                skipped_worktrees[wt_path_str] = "claim_lock_unavailable"

        # Phase 2: Prune already-merged local feature/release branches via `git branch -d`.
        all_branches_proc = self._run_git(
            ["for-each-ref", "--format=%(refname:short)", "refs/heads"]
        )
        merged_proc = self._run_git(
            ["for-each-ref", "--format=%(refname:short)", f"--merged={resolved_base}", "refs/heads"]
        )
        if merged_proc.returncode != 0:
            detail = (
                merged_proc.stderr or merged_proc.stdout or f"exit {merged_proc.returncode}"
            ).strip()
            errors.append(f"merged branch listing failed: {detail}")
        else:
            merged_set = {
                raw.strip().removeprefix("refs/heads/")
                for raw in merged_proc.stdout.splitlines()
                if raw.strip()
            }
            all_branches = (
                [
                    raw.strip().removeprefix("refs/heads/")
                    for raw in all_branches_proc.stdout.splitlines()
                    if raw.strip()
                ]
                if all_branches_proc.returncode == 0
                else sorted(merged_set)
            )
            for branch in all_branches:
                if branch in effective_protected:
                    skipped_branches[branch] = f"protected_branch:{branch}"
                    continue
                if branch in checked_out_branches:
                    skipped_branches[branch] = "checked_out_in_worktree"
                    continue
                if branch in active_branches:
                    skipped_branches[branch] = "active_shift_branch"
                    continue
                if branch not in merged_set:
                    skipped_branches[branch] = "unmerged_branch"
                    continue

                if dry_run:
                    pruned_branches.append(branch)
                    continue

                del_proc = self._run_git(["branch", "-d", branch])
                if del_proc.returncode == 0:
                    pruned_branches.append(branch)
                else:
                    detail = (
                        del_proc.stderr or del_proc.stdout or f"exit {del_proc.returncode}"
                    ).strip()
                    errors.append(f"branch delete failed for {branch}: {detail}")
                    skipped_branches[branch] = "delete_failed"

        return PruneReceipt(
            pruned_branches=pruned_branches,
            pruned_release_worktrees=pruned_release_worktrees,
            skipped_branches=skipped_branches,
            skipped_worktrees=skipped_worktrees,
            dry_run=dry_run,
            base_ref=resolved_base,
            timestamp=ts,
            errors=errors,
        )

    def compact_journal(
        self,
        journal_path: str | Path,
        *,
        entity_key: str | None = None,
        tail_window: int | None = None,
        quarantine_path: str | Path | None = None,
        dry_run: bool = False,
    ) -> CompactionReceipt:
        """Atomically compact a JSONL journal via ``journal_compactor``."""
        return compact_jsonl_journal(
            journal_path,
            entity_key=entity_key,
            tail_window=tail_window,
            quarantine_path=quarantine_path,
            dry_run=dry_run,
        )

    def get_lock_contention_summary(self) -> dict[str, Any]:
        """Return cross-OS lock contention telemetry for ``worktree_claim_lock``."""
        return get_lock_contention_summary()

    def sweep_lease_aware(
        self,
        *,
        base_ref: str = "HEAD",
        dry_run: bool = True,
        bus_dirs: Iterable[str | Path] = (),
        unlock_unleased_locked: bool = False,
        receipt_path: str | Path | None = None,
    ) -> LeaseAwareSweepReceipt:
        """Invoke the lease-aware sweeper for stale/locked ``pool/*`` and ``sniper/*`` worktrees."""
        effective_bus_dirs = list(bus_dirs)
        if self.shifts_dir is not None:
            effective_bus_dirs.append(self.shifts_dir)
        if dry_run:
            return sweep_stale_and_locked_worktrees(
                self.repo_root,
                base_ref=base_ref,
                dry_run=True,
                bus_dirs=effective_bus_dirs,
                protected_branches=self.protected_branches,
                unlock_unleased_locked=unlock_unleased_locked,
                receipt_path=receipt_path,
            )
        with worktree_claim_lock(self.repo_root):
            return sweep_stale_and_locked_worktrees(
                self.repo_root,
                base_ref=base_ref,
                dry_run=False,
                bus_dirs=effective_bus_dirs,
                protected_branches=self.protected_branches,
                unlock_unleased_locked=unlock_unleased_locked,
                receipt_path=receipt_path,
            )

    def reap_via_safe_reaper(
        self,
        *,
        dry_run: bool = False,
        base_ref: str | None = None,
    ) -> dict[str, Any]:
        """Delegate safe stale-worktree reaping to doctor_cells.worktrees_shifts."""
        from fractalpus.doctor_cells.worktrees_shifts import reap_stale_worktrees

        return reap_stale_worktrees(
            self.repo_root,
            base_ref=base_ref,
            dry_run=dry_run,
        )


__all__ = [
    "DEFAULT_MIN_AGE_SECONDS",
    "DEFAULT_PER_GIT_TIMEOUT_SECONDS",
    "DEFAULT_SCAN_DEADLINE_SECONDS",
    "DiskHeadroomSnapshot",
    "DiskWorktreeWatchdog",
    "PruneReceipt",
    "WatchdogSweepReceipt",
    "WorktreeRecord",
    "collect_active_shift_worktree_info",
    "get_lock_contention_summary",
    "reset_lock_contention_samples",
    "worktree_claim_lock",
]
