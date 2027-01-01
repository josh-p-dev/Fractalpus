"""Safe orphaned browser session & stale lock reclaimer under memory pressure.

Pure Python stdlib module for deterministic, Canon Law 1 compliant reclamation
of orphaned Chrome profile lock artifacts:

- Zero hardcoded host paths or usernames.
- Zero invented concurrency caps (no static worker/tab/session ceilings).
- Never kills processes by name, never uses CDP/headless bypasses.
- Never touches default/forbidden Chrome profiles or symlinks escaping the
  profile root.
- Atomic receipt persistence via ``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import ctypes
import math
import os
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.chrome_profile_pool import (
    CHROME_LOCK_FILES,
    _is_forbidden_chrome_profile,
    _is_within_root,
    _normalize_slash_path,
)
from fractalpus.fs_atomic import atomic_write_json

DEFAULT_STALE_LOCK_AGE_SECONDS = 300.0
DEFAULT_PRESSURE_RATIO_THRESHOLD = 0.85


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
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("stale_lock_age_seconds must be a finite non-negative number")
    age = float(value)
    if not math.isfinite(age) or age < 0.0:
        raise ValueError("stale_lock_age_seconds must be a finite non-negative number")
    return age


def _safe_threshold(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("pressure_ratio_threshold must be in (0.0, 1.0]")
    threshold = float(value)
    if not math.isfinite(threshold) or threshold <= 0.0 or threshold > 1.0:
        raise ValueError("pressure_ratio_threshold must be in (0.0, 1.0]")
    return threshold


def _valid_pid(owner_pid: Any) -> int | None:
    if owner_pid is None or isinstance(owner_pid, bool) or not isinstance(owner_pid, int):
        return None
    if owner_pid <= 0:
        return None
    return owner_pid


def _extract_target(target: Any) -> tuple[Path | str, int | None]:
    if isinstance(target, (str, Path)):
        return target, None
    if isinstance(target, Mapping):
        return target.get("profile_dir", ""), target.get("owner_pid")
    return getattr(target, "profile_dir", ""), getattr(target, "owner_pid", None)


@dataclass(frozen=True)
class MemoryPressureSnapshot:
    """Immutable snapshot of host memory pressure."""

    total_bytes: int | None
    available_bytes: int | None
    used_ratio: float | None
    pressure_ratio_threshold: float
    high_pressure: bool
    source: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_bytes": self.total_bytes,
            "available_bytes": self.available_bytes,
            "used_ratio": self.used_ratio,
            "pressure_ratio_threshold": self.pressure_ratio_threshold,
            "high_pressure": self.high_pressure,
            "source": self.source,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class OrphanReclaimAction:
    """Immutable outcome for a single target profile directory."""

    profile_dir: str
    owner_pid: int | None
    action: str
    reason: str
    removed_locks: tuple[str, ...]
    skipped_locks: tuple[str, ...]
    reclaim_fn_invoked: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_dir": self.profile_dir,
            "owner_pid": self.owner_pid,
            "action": self.action,
            "reason": self.reason,
            "removed_locks": list(self.removed_locks),
            "skipped_locks": list(self.skipped_locks),
            "reclaim_fn_invoked": self.reclaim_fn_invoked,
        }


@dataclass(frozen=True)
class OrphanReclaimReport:
    """Immutable batch report for orphaned browser session reclamation."""

    checked_at: float
    stale_lock_age_seconds: float
    memory_pressure: MemoryPressureSnapshot
    actions: tuple[OrphanReclaimAction, ...]
    reclaimed_count: int
    deferred_count: int
    skipped_count: int
    refused_count: int
    receipt_path: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_at": self.checked_at,
            "stale_lock_age_seconds": self.stale_lock_age_seconds,
            "memory_pressure": self.memory_pressure.to_dict(),
            "actions": [item.to_dict() for item in self.actions],
            "reclaimed_count": self.reclaimed_count,
            "deferred_count": self.deferred_count,
            "skipped_count": self.skipped_count,
            "refused_count": self.refused_count,
            "receipt_path": self.receipt_path,
        }


def _to_finite_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite non-negative number")
    num = float(value)
    if not math.isfinite(num) or num < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return int(num)


def evaluate_memory_pressure(
    raw: Any,
    *,
    pressure_ratio_threshold: float = DEFAULT_PRESSURE_RATIO_THRESHOLD,
) -> MemoryPressureSnapshot:
    """Validate and classify a raw memory snapshot mapping.

    Fails closed (raises ``ValueError``) on bad types, non-finite numbers,
    negative values, ``total_bytes <= 0``, or ``available_bytes > total_bytes``.
    """
    threshold = _safe_threshold(pressure_ratio_threshold)
    if not isinstance(raw, Mapping):
        raise TypeError("memory snapshot must be a mapping")
    if "total_bytes" not in raw or "available_bytes" not in raw:
        raise ValueError("memory snapshot must include total_bytes and available_bytes")

    total_bytes = _to_finite_non_negative_int(raw["total_bytes"], "total_bytes")
    available_bytes = _to_finite_non_negative_int(raw["available_bytes"], "available_bytes")
    if total_bytes <= 0:
        raise ValueError("total_bytes must be greater than zero")
    if available_bytes > total_bytes:
        raise ValueError("available_bytes cannot exceed total_bytes")

    used_ratio = (total_bytes - available_bytes) / total_bytes
    high_pressure = used_ratio >= threshold
    source = str(raw.get("source", "custom"))
    reason = "used_ratio_at_or_above_threshold" if high_pressure else "below_pressure_threshold"
    return MemoryPressureSnapshot(
        total_bytes=total_bytes,
        available_bytes=available_bytes,
        used_ratio=used_ratio,
        pressure_ratio_threshold=threshold,
        high_pressure=high_pressure,
        source=source,
        reason=reason,
    )


def _probe_windows_memory() -> tuple[int, int] | None:
    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    kernel32 = getattr(ctypes, "windll", None)
    if kernel32 is None or not hasattr(kernel32, "kernel32"):
        return None
    if not kernel32.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return int(status.ullTotalPhys), int(status.ullAvailPhys)


def _probe_linux_memory() -> tuple[int, int] | None:
    meminfo_path = Path("/proc/meminfo")
    if not meminfo_path.is_file():
        return None
    total_kb: int | None = None
    avail_kb: int | None = None
    for line in meminfo_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2:
                total_kb = int(parts[1])
        elif line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2:
                avail_kb = int(parts[1])
        if total_kb is not None and avail_kb is not None:
            break
    if total_kb is None or avail_kb is None:
        return None
    return total_kb * 1024, avail_kb * 1024


def default_memory_pressure_probe(
    *,
    pressure_ratio_threshold: float = DEFAULT_PRESSURE_RATIO_THRESHOLD,
) -> MemoryPressureSnapshot:
    """Probe live host memory pressure using OS stdlib APIs with safe fallback."""
    threshold = _safe_threshold(pressure_ratio_threshold)
    try:
        if sys.platform == "win32":
            result = _probe_windows_memory()
            source = "windows_global_memory_status"
        elif sys.platform.startswith("linux"):
            result = _probe_linux_memory()
            source = "linux_proc_meminfo"
        else:
            result = None
            source = "unavailable"
    except (OSError, ValueError):
        result = None
        source = "unavailable"

    if result is None:
        return MemoryPressureSnapshot(
            total_bytes=None,
            available_bytes=None,
            used_ratio=None,
            pressure_ratio_threshold=threshold,
            high_pressure=False,
            source="unavailable",
            reason="memory_probe_unavailable",
        )

    total_bytes, available_bytes = result
    try:
        return evaluate_memory_pressure(
            {
                "total_bytes": total_bytes,
                "available_bytes": available_bytes,
                "source": source,
            },
            pressure_ratio_threshold=threshold,
        )
    except ValueError:
        return MemoryPressureSnapshot(
            total_bytes=None,
            available_bytes=None,
            used_ratio=None,
            pressure_ratio_threshold=threshold,
            high_pressure=False,
            source="unavailable",
            reason="memory_probe_invalid_reading",
        )


def _remove_safe_locks(
    root: Path,
    *,
    now: float,
    stale_age: float,
    allow_aged_regular: bool,
    allow_fresh_regular: bool,
) -> tuple[tuple[str, ...], tuple[str, ...], bool, bool, bool]:
    """Inspect and optionally unlink safe Chrome lock artifacts inside ``root``.

    Returns ``(removed, skipped, saw_any, saw_broken_symlink, saw_aged)``.
    """
    removed: list[str] = []
    skipped: list[str] = []
    saw_any = False
    saw_broken_symlink = False
    saw_aged = False

    for name in CHROME_LOCK_FILES:
        candidate = root / name
        try:
            is_symlink = candidate.is_symlink()
            if not is_symlink and not candidate.exists():
                continue
            saw_any = True
            target_within_root = _is_within_root(candidate, root)
            is_broken_symlink = is_symlink and not candidate.exists()
            lstat = os.lstat(candidate)
            age_seconds = max(0.0, now - float(lstat.st_mtime))
            is_aged = age_seconds >= stale_age
        except OSError:
            continue

        if is_broken_symlink:
            saw_broken_symlink = True
        if is_aged:
            saw_aged = True

        if is_symlink and not target_within_root and not is_broken_symlink:
            skipped.append(name)
            continue

        should_remove = (
            is_broken_symlink
            or allow_fresh_regular
            or (allow_aged_regular and is_aged)
        )
        if not should_remove:
            skipped.append(name)
            continue

        try:
            if is_symlink or (target_within_root and candidate.is_file()):
                candidate.unlink()
                removed.append(name)
            else:
                skipped.append(name)
        except OSError:
            skipped.append(name)

    return tuple(removed), tuple(skipped), saw_any, saw_broken_symlink, saw_aged


def reclaim_orphaned_sessions(
    targets: Iterable[Any],
    *,
    pid_alive_fn: Callable[[int], bool] | None = None,
    memory_pressure_fn: Callable[[], Any] | None = None,
    reclaim_fn: Callable[[int, str], Any] | None = None,
    clock: Callable[[], float] = time.time,
    stale_lock_age_seconds: float = DEFAULT_STALE_LOCK_AGE_SECONDS,
    pressure_ratio_threshold: float = DEFAULT_PRESSURE_RATIO_THRESHOLD,
    receipt_path: Path | str | None = None,
) -> OrphanReclaimReport:
    """Reclaim orphaned Chrome profile locks according to PID liveness and memory pressure."""
    now = _safe_clock(clock)
    stale_age = _safe_stale_age(stale_lock_age_seconds)
    threshold = _safe_threshold(pressure_ratio_threshold)
    checker = pid_alive_fn if pid_alive_fn is not None else _default_pid_alive

    if memory_pressure_fn is not None:
        raw_pressure = memory_pressure_fn()
        if isinstance(raw_pressure, MemoryPressureSnapshot):
            pressure = raw_pressure
        else:
            pressure = evaluate_memory_pressure(
                raw_pressure,
                pressure_ratio_threshold=threshold,
            )
    else:
        pressure = default_memory_pressure_probe(pressure_ratio_threshold=threshold)

    actions: list[OrphanReclaimAction] = []
    for target in targets:
        profile_dir, raw_pid = _extract_target(target)
        raw_dir = str(profile_dir)
        norm_dir = _normalize_slash_path(raw_dir)
        valid_pid = _valid_pid(raw_pid)

        if _is_forbidden_chrome_profile(raw_dir):
            actions.append(
                OrphanReclaimAction(
                    profile_dir=norm_dir,
                    owner_pid=valid_pid,
                    action="refused",
                    reason="forbidden_chrome_profile",
                    removed_locks=(),
                    skipped_locks=(),
                    reclaim_fn_invoked=False,
                )
            )
            continue

        root = Path(raw_dir)
        if not root.exists() or not root.is_dir():
            actions.append(
                OrphanReclaimAction(
                    profile_dir=norm_dir,
                    owner_pid=valid_pid,
                    action="skipped",
                    reason="missing_dir",
                    removed_locks=(),
                    skipped_locks=(),
                    reclaim_fn_invoked=False,
                )
            )
            continue

        if valid_pid is not None and bool(checker(valid_pid)):
            actions.append(
                OrphanReclaimAction(
                    profile_dir=norm_dir,
                    owner_pid=valid_pid,
                    action="skipped",
                    reason="owner_pid_alive",
                    removed_locks=(),
                    skipped_locks=(),
                    reclaim_fn_invoked=False,
                )
            )
            continue

        if valid_pid is not None:
            removed, skipped, _saw_any, _saw_broken, _saw_aged = _remove_safe_locks(
                root,
                now=now,
                stale_age=stale_age,
                allow_aged_regular=True,
                allow_fresh_regular=True,
            )
            invoked = False
            if reclaim_fn is not None:
                reclaim_fn(valid_pid, norm_dir)
                invoked = True
            actions.append(
                OrphanReclaimAction(
                    profile_dir=norm_dir,
                    owner_pid=valid_pid,
                    action="reclaimed",
                    reason="owner_pid_dead",
                    removed_locks=removed,
                    skipped_locks=skipped,
                    reclaim_fn_invoked=invoked,
                )
            )
            continue

        # Unknown owner PID: broken symlinks are always reclaimed; aged locks
        # are reclaimed under high memory pressure and deferred under low pressure.
        removed, skipped, saw_any, saw_broken, saw_aged = _remove_safe_locks(
            root,
            now=now,
            stale_age=stale_age,
            allow_aged_regular=pressure.high_pressure,
            allow_fresh_regular=False,
        )
        if not saw_any:
            action = "skipped"
            reason = "no_locks"
        elif removed:
            action = "reclaimed"
            if saw_broken and not pressure.high_pressure:
                reason = "broken_symlink_lock"
            elif pressure.high_pressure:
                reason = "high_memory_pressure_aged_lock"
            else:
                reason = "stale_lock_removed"
        elif saw_aged and not pressure.high_pressure:
            action = "deferred"
            reason = "low_memory_pressure"
        elif skipped:
            action = "skipped"
            reason = "fresh_lock_unknown_owner" if not saw_aged else "locks_skipped"
        else:
            action = "skipped"
            reason = "no_locks_removed"

        actions.append(
            OrphanReclaimAction(
                profile_dir=norm_dir,
                owner_pid=None,
                action=action,
                reason=reason,
                removed_locks=removed,
                skipped_locks=skipped,
                reclaim_fn_invoked=False,
            )
        )

    reclaimed_count = sum(1 for item in actions if item.action == "reclaimed")
    deferred_count = sum(1 for item in actions if item.action == "deferred")
    skipped_count = sum(1 for item in actions if item.action == "skipped")
    refused_count = sum(1 for item in actions if item.action == "refused")
    receipt_str = str(receipt_path) if receipt_path is not None else None

    report = OrphanReclaimReport(
        checked_at=now,
        stale_lock_age_seconds=stale_age,
        memory_pressure=pressure,
        actions=tuple(actions),
        reclaimed_count=reclaimed_count,
        deferred_count=deferred_count,
        skipped_count=skipped_count,
        refused_count=refused_count,
        receipt_path=receipt_str,
    )

    if receipt_path is not None:
        atomic_write_json(receipt_path, report.to_dict())

    return report
