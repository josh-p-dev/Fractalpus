"""Live Chrome profile session health & lock-contention probe.

Pure Python stdlib module for deterministic inspection and safe remediation of
Chrome singleton lock artifacts inside isolated profile directories:

- Classifies profile health deterministically into:
  ``healthy``, ``stale_lock``, ``active_contention``, ``tier_b_paused``,
  ``missing_dir``, ``forbidden_profile``, or ``corrupt_pause_flag``.
- Accepts injectable ``pid_alive_fn`` and ``clock`` so stale-lock detection is
  100% deterministic and unit-testable without real Chrome processes.
- Never follows symlinks outside the profile directory during inspection or
  remediation, and never removes locks while a profile is under active
  contention.
- Zero invented concurrency caps, zero hardcoded usernames/paths, and strict
  Canon Law 1 compliance (no CDP/headless bypasses).
"""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.browser_orphan_reclaimer import (
    reclaim_orphaned_sessions,
)
from fractalpus.desktop_pool.chrome_profile_pool import (
    CHROME_LOCK_FILES,
    TIER_B_PAUSE_FILENAME,
    _is_forbidden_chrome_profile,
    _is_within_root,
    _normalize_slash_path,
)

DEFAULT_STALE_LOCK_AGE_SECONDS = 300.0

HEALTH_STATUS_HEALTHY = "healthy"
HEALTH_STATUS_STALE_LOCK = "stale_lock"
HEALTH_STATUS_ACTIVE_CONTENTION = "active_contention"
HEALTH_STATUS_TIER_B_PAUSED = "tier_b_paused"
HEALTH_STATUS_MISSING_DIR = "missing_dir"
HEALTH_STATUS_FORBIDDEN_PROFILE = "forbidden_profile"
HEALTH_STATUS_CORRUPT_PAUSE_FLAG = "corrupt_pause_flag"


def _default_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` appears alive according to ``os.kill(pid, 0)``."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _safe_clock(clock: Callable[[], float]) -> float:
    now = float(clock())
    if not math.isfinite(now):
        raise ValueError("clock returned non-finite timestamp")
    return now


def _safe_stale_age(value: float) -> float:
    age = float(value)
    if not math.isfinite(age) or age < 0.0:
        raise ValueError("stale_lock_age_seconds must be a finite non-negative number")
    return age


@dataclass(frozen=True)
class LockArtifactReport:
    """Immutable inspection snapshot for one Chrome lockfile candidate."""

    name: str
    is_symlink: bool
    target_within_root: bool
    is_broken_symlink: bool
    size_bytes: int | None
    mtime: float | None
    age_seconds: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "is_symlink": self.is_symlink,
            "target_within_root": self.target_within_root,
            "is_broken_symlink": self.is_broken_symlink,
            "size_bytes": self.size_bytes,
            "mtime": self.mtime,
            "age_seconds": self.age_seconds,
        }


@dataclass(frozen=True)
class ChromeProfileHealthReport:
    """Immutable health report for one isolated Chrome profile directory."""

    profile_dir: str
    status: str
    healthy: bool
    lock_artifacts: tuple[LockArtifactReport, ...]
    lock_count: int
    owner_pid: int | None
    owner_pid_alive: bool | None
    pause_category: str | None
    pause_reason: str | None
    reasons: tuple[str, ...]
    stale_lock_age_seconds: float
    checked_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_dir": self.profile_dir,
            "status": self.status,
            "healthy": self.healthy,
            "lock_artifacts": [item.to_dict() for item in self.lock_artifacts],
            "lock_count": self.lock_count,
            "owner_pid": self.owner_pid,
            "owner_pid_alive": self.owner_pid_alive,
            "pause_category": self.pause_category,
            "pause_reason": self.pause_reason,
            "reasons": list(self.reasons),
            "stale_lock_age_seconds": self.stale_lock_age_seconds,
            "checked_at": self.checked_at,
        }


@dataclass(frozen=True)
class StaleLockRemediationReport:
    """Immutable result of attempting safe stale-lock remediation."""

    profile_dir: str
    status_before: str
    status_after: str
    removed_locks: tuple[str, ...]
    skipped_locks: tuple[str, ...]
    remediated: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_dir": self.profile_dir,
            "status_before": self.status_before,
            "status_after": self.status_after,
            "removed_locks": list(self.removed_locks),
            "skipped_locks": list(self.skipped_locks),
            "remediated": self.remediated,
            "reason": self.reason,
        }


def _inspect_lock_artifacts(
    root: Path,
    *,
    now: float,
) -> tuple[LockArtifactReport, ...]:
    artifacts: list[LockArtifactReport] = []
    for name in CHROME_LOCK_FILES:
        candidate = root / name
        try:
            is_symlink = candidate.is_symlink()
            if not is_symlink and not candidate.exists():
                continue
            target_within_root = _is_within_root(candidate, root)
            is_broken_symlink = is_symlink and not candidate.exists()
            lstat = os.lstat(candidate)
            mtime = float(lstat.st_mtime)
            age_seconds = max(0.0, now - mtime)
            size_bytes = int(lstat.st_size)
        except OSError:
            continue
        artifacts.append(
            LockArtifactReport(
                name=name,
                is_symlink=is_symlink,
                target_within_root=target_within_root,
                is_broken_symlink=is_broken_symlink,
                size_bytes=size_bytes,
                mtime=mtime,
                age_seconds=age_seconds,
            )
        )
    return tuple(artifacts)


def _inspect_pause_flag(root: Path) -> tuple[str | None, str | None, str | None]:
    """Return ``(state, category, reason)`` for ``.tier_b_pause.json``."""
    flag_path = root / TIER_B_PAUSE_FILENAME
    try:
        if flag_path.is_symlink() and not _is_within_root(flag_path, root):
            return "corrupt", None, "pause_flag_symlink_outside_root"
        if not flag_path.is_file():
            return None, None, None
        raw = json.loads(flag_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "corrupt", None, "pause_flag_unreadable_or_invalid_json"
    if not isinstance(raw, dict) or raw.get("status") != "paused_tier_b":
        return "corrupt", None, "pause_flag_invalid_schema"
    category = str(raw.get("category", "manual"))
    reason = str(raw.get("reason", "tier_b_pause"))
    return "paused", category, reason


def probe_profile_health(
    profile_dir: Path | str,
    *,
    owner_pid: int | None = None,
    pid_alive_fn: Callable[[int], bool] | None = None,
    clock: Callable[[], float] = time.time,
    stale_lock_age_seconds: float = DEFAULT_STALE_LOCK_AGE_SECONDS,
) -> ChromeProfileHealthReport:
    """Inspect a single Chrome profile directory and classify its health."""
    now = _safe_clock(clock)
    stale_age = _safe_stale_age(stale_lock_age_seconds)
    raw_dir = str(profile_dir)
    norm_dir = _normalize_slash_path(raw_dir)
    checker = pid_alive_fn if pid_alive_fn is not None else _default_pid_alive

    valid_pid: int | None = None
    pid_alive: bool | None = None
    if owner_pid is not None and not isinstance(owner_pid, bool) and isinstance(owner_pid, int) and owner_pid > 0:
        valid_pid = owner_pid
        pid_alive = bool(checker(owner_pid))

    if _is_forbidden_chrome_profile(raw_dir):
        return ChromeProfileHealthReport(
            profile_dir=norm_dir,
            status=HEALTH_STATUS_FORBIDDEN_PROFILE,
            healthy=False,
            lock_artifacts=(),
            lock_count=0,
            owner_pid=valid_pid,
            owner_pid_alive=pid_alive,
            pause_category=None,
            pause_reason=None,
            reasons=("default_chrome_profile_forbidden",),
            stale_lock_age_seconds=stale_age,
            checked_at=now,
        )

    root = Path(raw_dir)
    if not root.exists() or not root.is_dir():
        return ChromeProfileHealthReport(
            profile_dir=norm_dir,
            status=HEALTH_STATUS_MISSING_DIR,
            healthy=False,
            lock_artifacts=(),
            lock_count=0,
            owner_pid=valid_pid,
            owner_pid_alive=pid_alive,
            pause_category=None,
            pause_reason=None,
            reasons=("profile_dir_missing",),
            stale_lock_age_seconds=stale_age,
            checked_at=now,
        )

    pause_state, pause_category, pause_reason = _inspect_pause_flag(root)
    lock_artifacts = _inspect_lock_artifacts(root, now=now)
    lock_count = len(lock_artifacts)

    if pause_state == "corrupt":
        return ChromeProfileHealthReport(
            profile_dir=norm_dir,
            status=HEALTH_STATUS_CORRUPT_PAUSE_FLAG,
            healthy=False,
            lock_artifacts=lock_artifacts,
            lock_count=lock_count,
            owner_pid=valid_pid,
            owner_pid_alive=pid_alive,
            pause_category=None,
            pause_reason=pause_reason,
            reasons=(pause_reason or "pause_flag_corrupt",),
            stale_lock_age_seconds=stale_age,
            checked_at=now,
        )

    if pause_state == "paused":
        return ChromeProfileHealthReport(
            profile_dir=norm_dir,
            status=HEALTH_STATUS_TIER_B_PAUSED,
            healthy=False,
            lock_artifacts=lock_artifacts,
            lock_count=lock_count,
            owner_pid=valid_pid,
            owner_pid_alive=pid_alive,
            pause_category=pause_category,
            pause_reason=pause_reason,
            reasons=(f"tier_b_paused:{pause_category}",),
            stale_lock_age_seconds=stale_age,
            checked_at=now,
        )

    if lock_count == 0:
        return ChromeProfileHealthReport(
            profile_dir=norm_dir,
            status=HEALTH_STATUS_HEALTHY,
            healthy=True,
            lock_artifacts=(),
            lock_count=0,
            owner_pid=valid_pid,
            owner_pid_alive=pid_alive,
            pause_category=None,
            pause_reason=None,
            reasons=("no_locks_no_pause",),
            stale_lock_age_seconds=stale_age,
            checked_at=now,
        )

    reasons: list[str] = []
    if pid_alive is True:
        reasons.append("owner_pid_alive_with_locks")
        status = HEALTH_STATUS_ACTIVE_CONTENTION
    elif pid_alive is False:
        reasons.append("owner_pid_dead_with_locks")
        status = HEALTH_STATUS_STALE_LOCK
    else:
        any_broken = any(item.is_broken_symlink for item in lock_artifacts)
        all_aged = all(
            item.age_seconds is not None and item.age_seconds >= stale_age
            for item in lock_artifacts
        )
        if any_broken and all_aged:
            reasons.append("broken_symlink_and_aged_locks")
            status = HEALTH_STATUS_STALE_LOCK
        elif any_broken:
            reasons.append("broken_symlink_lock")
            status = HEALTH_STATUS_STALE_LOCK
        elif all_aged:
            reasons.append("lock_age_exceeded_threshold")
            status = HEALTH_STATUS_STALE_LOCK
        else:
            reasons.append("fresh_lock_unknown_owner")
            status = HEALTH_STATUS_ACTIVE_CONTENTION

    return ChromeProfileHealthReport(
        profile_dir=norm_dir,
        status=status,
        healthy=False,
        lock_artifacts=lock_artifacts,
        lock_count=lock_count,
        owner_pid=valid_pid,
        owner_pid_alive=pid_alive,
        pause_category=None,
        pause_reason=None,
        reasons=tuple(reasons),
        stale_lock_age_seconds=stale_age,
        checked_at=now,
    )


def _extract_target(target: Any) -> tuple[Path | str, int | None]:
    if isinstance(target, (str, Path)):
        return target, None
    if isinstance(target, dict):
        return target.get("profile_dir", ""), target.get("owner_pid")
    return getattr(target, "profile_dir", ""), getattr(target, "owner_pid", None)


def sweep_pool_health(
    targets: Iterable[Any],
    *,
    pid_alive_fn: Callable[[int], bool] | None = None,
    clock: Callable[[], float] = time.time,
    stale_lock_age_seconds: float = DEFAULT_STALE_LOCK_AGE_SECONDS,
    reclaim_orphans: bool = False,
    memory_pressure_fn: Callable[[], Any] | None = None,
    reclaim_fn: Callable[[int, str], Any] | None = None,
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Batch health probe across multiple profile directories or leases."""
    now = _safe_clock(clock)
    target_list = list(targets)
    reports: list[ChromeProfileHealthReport] = []
    counts: dict[str, int] = {}
    for target in target_list:
        profile_dir, owner_pid = _extract_target(target)
        report = probe_profile_health(
            profile_dir,
            owner_pid=owner_pid,
            pid_alive_fn=pid_alive_fn,
            clock=lambda: now,
            stale_lock_age_seconds=stale_lock_age_seconds,
        )
        reports.append(report)
        counts[report.status] = counts.get(report.status, 0) + 1
    healthy_count = sum(1 for item in reports if item.healthy)
    result: dict[str, Any] = {
        "total_profiles": len(reports),
        "healthy_count": healthy_count,
        "unhealthy_count": len(reports) - healthy_count,
        "status_counts": counts,
        "reports": [item.to_dict() for item in reports],
        "checked_at": now,
    }
    if reclaim_orphans:
        reclaim_report = reclaim_orphaned_sessions(
            target_list,
            pid_alive_fn=pid_alive_fn,
            memory_pressure_fn=memory_pressure_fn,
            reclaim_fn=reclaim_fn,
            clock=lambda: now,
            stale_lock_age_seconds=stale_lock_age_seconds,
            receipt_path=receipt_path,
        )
        result["orphan_reclamation"] = reclaim_report.to_dict()
    return result


def remediate_stale_locks(
    profile_dir: Path | str,
    *,
    owner_pid: int | None = None,
    pid_alive_fn: Callable[[int], bool] | None = None,
    clock: Callable[[], float] = time.time,
    stale_lock_age_seconds: float = DEFAULT_STALE_LOCK_AGE_SECONDS,
) -> StaleLockRemediationReport:
    """Safely remove stale Chrome singleton lockfiles inside ``profile_dir``.

    Refuses to touch locks when the profile is in ``active_contention``,
    ``forbidden_profile``, ``missing_dir``, ``tier_b_paused``, or
    ``corrupt_pause_flag``. Never follows symlinks outside ``profile_dir``.
    """
    before = probe_profile_health(
        profile_dir,
        owner_pid=owner_pid,
        pid_alive_fn=pid_alive_fn,
        clock=clock,
        stale_lock_age_seconds=stale_lock_age_seconds,
    )
    if before.status != HEALTH_STATUS_STALE_LOCK:
        return StaleLockRemediationReport(
            profile_dir=before.profile_dir,
            status_before=before.status,
            status_after=before.status,
            removed_locks=(),
            skipped_locks=tuple(item.name for item in before.lock_artifacts),
            remediated=False,
            reason=f"skipped_status:{before.status}",
        )

    root = Path(profile_dir)
    removed: list[str] = []
    skipped: list[str] = []
    for artifact in before.lock_artifacts:
        candidate = root / artifact.name
        try:
            if artifact.is_symlink:
                if not artifact.target_within_root and not artifact.is_broken_symlink:
                    skipped.append(artifact.name)
                    continue
                candidate.unlink()
                removed.append(artifact.name)
            elif artifact.target_within_root and candidate.is_file():
                candidate.unlink()
                removed.append(artifact.name)
            else:
                skipped.append(artifact.name)
        except OSError:
            skipped.append(artifact.name)

    after = probe_profile_health(
        profile_dir,
        owner_pid=owner_pid,
        pid_alive_fn=pid_alive_fn,
        clock=clock,
        stale_lock_age_seconds=stale_lock_age_seconds,
    )
    return StaleLockRemediationReport(
        profile_dir=before.profile_dir,
        status_before=before.status,
        status_after=after.status,
        removed_locks=tuple(removed),
        skipped_locks=tuple(skipped),
        remediated=bool(removed),
        reason="stale_locks_removed" if removed else "no_locks_removed",
    )
