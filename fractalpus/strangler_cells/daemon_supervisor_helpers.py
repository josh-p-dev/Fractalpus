"""Cohesive helper cells extracted from ``fractalpus.autopilot.daemon_supervisor``.

GM-2 (#9143, Epic #9135) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.autopilot.daemon_supervisor``
  at module load time.
- Uses ``fractalpus.fs_atomic`` for atomic file writes and transient error classification.
- Python 3.10+ stdlib only (uses ``datetime.timezone.utc``, never ``datetime.UTC``).
- Zero ``INVENTED_CAP``.
- Strictly ``< 800 LOC``.
"""

from __future__ import annotations

import json
import math
import os
import random
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import (
    atomic_write_json as _fs_atomic_write_json,
)
from fractalpus.fs_atomic import (
    is_transient_fs_error as _is_transient_fs_error,
)

WIN32_BELOW_NORMAL_PRIORITY_CLASS: int = 0x00004000
WIN32_PROCESS_MODE_BACKGROUND_BEGIN: int = 0x00100000
_WIN32_DETACHED_PROCESS: int = 0x00000008
_WIN32_CREATE_NEW_CONSOLE: int = 0x00000010
_WIN32_CREATE_NO_WINDOW: int = 0x08000000

AUTOPILOT_PRESETS: dict[str, tuple[str, ...] | None] = {
    "watchdog": ("heartbeat", "cerebellum"),
    "safe": ("heartbeat", "cerebellum", "merge_train"),
    "full": None,
}


def resolve_preset_subsystems(
    preset: str | None,
    subsystems: Sequence[str] | None = None,
    *,
    presets: Mapping[str, tuple[str, ...] | None] = AUTOPILOT_PRESETS,
) -> list[str] | None:
    """Resolve ``--preset <watchdog|safe|full>`` and optional ``--subsystems`` into a list."""
    if preset is not None and str(preset).strip():
        key = str(preset).strip().lower()
        if key not in presets:
            valid = ", ".join(sorted(presets))
            raise ValueError(f"Unknown autopilot preset: {preset!r}. Valid presets: {valid}.")
        if subsystems is not None:
            raise ValueError("Cannot specify both --preset and --subsystems.")
        preset_val = presets[key]
        return list(preset_val) if preset_val is not None else None
    if subsystems is None:
        return None
    return [str(item).strip() for item in subsystems if str(item).strip()]


def apply_silent_popen_kwargs(
    kwargs: dict[str, Any],
    *,
    detached_flag: int = _WIN32_DETACHED_PROCESS,
    new_console_flag: int = _WIN32_CREATE_NEW_CONSOLE,
    no_window_flag: int = _WIN32_CREATE_NO_WINDOW,
) -> dict[str, Any]:
    """Force ``CREATE_NO_WINDOW`` + ``SW_HIDE`` on Win32 ``Popen`` calls unless opted out."""
    allow_console_window = bool(kwargs.pop("allow_console_window", False))
    if allow_console_window or os.environ.get(
        "FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", ""
    ).strip().lower() in {"1", "true", "yes", "on"}:
        return kwargs
    kwargs["creationflags"] = (
        int(kwargs.get("creationflags", 0) or 0) & ~(detached_flag | new_console_flag)
    ) | no_window_flag
    si = kwargs.get("startupinfo")
    if si is None and hasattr(subprocess, "STARTUPINFO"):
        si = subprocess.STARTUPINFO()
    if si is not None:
        si.dwFlags = int(getattr(si, "dwFlags", 0) or 0) | int(
            getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
        )
        si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
        kwargs["startupinfo"] = si
    return kwargs


def apply_windows_background_priority(
    *,
    platform: str | None = None,
    kernel32: Any | None = None,
) -> dict[str, Any]:
    """Lower current process priority on Windows using stdlib ``ctypes``.

    Attempts ``PROCESS_MODE_BACKGROUND_BEGIN`` first, falling back cleanly to
    ``BELOW_NORMAL_PRIORITY_CLASS`` if unsupported or denied. Safe no-op on
    non-Windows platforms or if ``ctypes`` calls fail.
    """
    if kernel32 is None and (platform or sys.platform) != "win32":
        return {
            "applied": False,
            "reason": "non_windows",
            "priority_class": None,
            "background_mode": False,
        }

    try:
        import ctypes

        k32 = kernel32 if kernel32 is not None else ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = k32.GetCurrentProcess()
        if not handle:
            return {
                "applied": False,
                "reason": "no_process_handle",
                "priority_class": None,
                "background_mode": False,
            }

        if k32.SetPriorityClass(handle, WIN32_PROCESS_MODE_BACKGROUND_BEGIN):
            return {
                "applied": True,
                "reason": "process_mode_background_begin",
                "priority_class": WIN32_PROCESS_MODE_BACKGROUND_BEGIN,
                "background_mode": True,
            }

        if k32.SetPriorityClass(handle, WIN32_BELOW_NORMAL_PRIORITY_CLASS):
            return {
                "applied": True,
                "reason": "below_normal_fallback",
                "priority_class": WIN32_BELOW_NORMAL_PRIORITY_CLASS,
                "background_mode": False,
            }

        return {
            "applied": False,
            "reason": "set_priority_class_failed",
            "priority_class": None,
            "background_mode": False,
        }
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        return {
            "applied": False,
            "reason": f"error:{type(exc).__name__}",
            "priority_class": None,
            "background_mode": False,
        }


def resolve_windowless_executable(
    executable: str | Path,
    *,
    shared_helper: Callable[[str | Path], Any] | None = None,
) -> str:
    """Resolve console executable to its windowless Windows sibling when available."""
    if callable(shared_helper):
        return str(shared_helper(executable))
    exe_str = str(executable)
    if os.name != "nt" or not exe_str:
        return exe_str
    path = Path(exe_str)
    mapping = {
        "python.exe": "pythonw.exe",
        "fractalpus-native.exe": "fractalpus-nativew.exe",
    }
    sibling_name = mapping.get(path.name.lower())
    if sibling_name is None:
        return exe_str
    sibling = path.with_name(sibling_name)
    if sibling.is_file():
        return str(sibling)
    return exe_str


def stat_sig(path: Path) -> tuple[int, int] | None:
    """Return ``(st_mtime_ns, st_size)`` or ``None`` if ``path`` cannot be stat'ed."""
    try:
        st = os.stat(path)
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def dir_sig(path: Path) -> tuple[int, int, int]:
    """Return a lightweight ``(file_count, max_mtime_ns, total_size)`` signature via ``os.scandir``."""
    count = 0
    max_mtime = 0
    total_size = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                count += 1
                if st.st_mtime_ns > max_mtime:
                    max_mtime = int(st.st_mtime_ns)
                total_size += int(st.st_size)
    except OSError:
        return (0, 0, 0)
    return (count, max_mtime, total_size)


def compute_repo_activity_fingerprint(
    repo_dir: Path | str,
    shifts_dir: Path | str | None = None,
) -> tuple[Any, ...]:
    """Pure in-process repo activity fingerprint using ``os.stat``/``os.scandir`` (0 subprocesses)."""
    repo = Path(repo_dir)
    resolved_shifts = Path(shifts_dir) if shifts_dir is not None else (repo / ".ops" / "shifts")
    ops_dir = repo / ".ops"
    git_dir = repo / ".git"
    if git_dir.is_file():
        try:
            first_line = git_dir.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            if first_line.lower().startswith("gitdir:"):
                raw_gitdir = first_line.split(":", 1)[1].strip()
                cand = Path(raw_gitdir)
                git_dir = cand if cand.is_absolute() else (repo / cand).resolve()
        except (OSError, IndexError):
            pass
    return (
        dir_sig(resolved_shifts),
        dir_sig(ops_dir / "bus_inbox"),
        stat_sig(ops_dir / "autopilot_daemon.pid"),
        stat_sig(git_dir / "HEAD"),
        stat_sig(git_dir / "index"),
    )


def count_active_shift_cards(shifts_dir: Path | str | None) -> int:
    """Pure in-process count of active shift card files in ``shifts_dir`` (0 subprocesses)."""
    if shifts_dir is None:
        return 0
    sdir = Path(shifts_dir)
    if not sdir.is_dir():
        return 0
    inactive_statuses = {
        "completed",
        "complete",
        "done",
        "closed",
        "stopped",
        "retired",
        "archived",
    }
    active = 0
    try:
        with os.scandir(sdir) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                lower = entry.name.lower()
                if not lower.endswith((".json", ".md")):
                    continue
                if lower.endswith(".json"):
                    try:
                        data = json.loads(
                            Path(entry.path).read_text(encoding="utf-8", errors="replace")
                        )
                        if isinstance(data, dict):
                            st = str(data.get("status") or "").strip().lower()
                            if st in inactive_statuses:
                                continue
                    except (OSError, ValueError, TypeError):
                        pass
                active += 1
    except OSError:
        return 0
    return active


def is_transient_windows_replace_error(exc: OSError) -> bool:
    """Return True if ``exc`` is a transient Windows/POSIX file-replace lock error."""
    return _is_transient_fs_error(exc)


def atomic_write_json(
    path: Path,
    payload: Mapping[str, Any],
    *,
    max_retries: int = 6,
    base_delay_sec: float = 0.02,
    max_delay_sec: float = 0.5,
    replace_fn: Callable[[str | Path, str | Path], Any] | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
) -> Path:
    """Atomically write JSON via ``fractalpus.fs_atomic`` (or injected hooks for testing)."""
    if replace_fn is None and sleep_fn is None:
        _fs_atomic_write_json(
            path,
            dict(payload),
            indent=2,
            sort_keys=True,
        )
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    do_replace = replace_fn or os.replace
    do_sleep = sleep_fn or time.sleep
    replaced = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        attempts = max(0, int(max_retries))
        for attempt in range(attempts + 1):
            try:
                do_replace(tmp_path, path)
                replaced = True
                return path
            except OSError as exc:
                if not is_transient_windows_replace_error(exc) or attempt >= attempts:
                    raise
                delay = min(max_delay_sec, base_delay_sec * (2**attempt))
                do_sleep(delay * random.uniform(0.5, 1.0))
        return path
    finally:
        if not replaced:
            tmp_path.unlink(missing_ok=True)


def read_json(path: Path, default: Any) -> Any:
    """Read JSON from ``path`` returning ``default`` if absent or unreadable."""
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def evaluate_backpressure_payload(
    gov: Mapping[str, Any],
    *,
    min_ram_headroom_default: float,
    cpu_pause_threshold: float,
    interval_seconds: float,
    evaluate_wave_admission_fn: Callable[..., Any],
) -> dict[str, Any]:
    """Compute dynamic backoff from live RAM/CPU/429 telemetry with zero static caps."""
    can_spawn = bool(gov.get("can_spawn", True))
    retry_after_sec = float(gov.get("retry_after_sec", 0.0) or 0.0)
    if not math.isfinite(retry_after_sec) or retry_after_sec < 0.0:
        retry_after_sec = 0.0
    free_ram_gb = float(gov.get("free_ram_gb", 0.0) or 0.0)
    if not math.isfinite(free_ram_gb):
        free_ram_gb = 0.0
    min_ram_gb = float(gov.get("min_ram_headroom_gb", min_ram_headroom_default))
    if not math.isfinite(min_ram_gb):
        min_ram_gb = float(min_ram_headroom_default)
    cpu_percent = float(gov.get("cpu_percent", 0.0) or 0.0)
    if not math.isfinite(cpu_percent):
        cpu_percent = 0.0
    reason = str(gov.get("reason") or "headroom_available")

    throttled = False
    backoff_sec = 0.0
    if retry_after_sec > 0.0:
        throttled = True
        backoff_sec = round(retry_after_sec, 3)
        reason = "rate_limit_backoff_active"
    elif not can_spawn:
        throttled = True
        if free_ram_gb < min_ram_gb:
            deficit_ratio = (min_ram_gb - free_ram_gb) / max(0.5, min_ram_gb)
            backoff_sec = round(max(1.0, interval_seconds * (1.0 + deficit_ratio * 2.0)), 3)
            reason = "ram_below_headroom"
        elif cpu_percent >= cpu_pause_threshold:
            backoff_sec = round(max(1.0, interval_seconds * 2.0), 3)
            reason = "cpu_saturated"
        else:
            backoff_sec = round(max(1.0, interval_seconds), 3)

    wave_admission = evaluate_wave_admission_fn(
        free_ram_gb=free_ram_gb,
        min_ram_headroom_gb=min_ram_gb,
        cpu_percent=cpu_percent,
        cpu_pause_threshold=float(cpu_pause_threshold),
        retry_after_sec=retry_after_sec,
        active_slots=int(gov.get("active_worktrees", 0) or 0),
        base_backoff_sec=max(1.0, float(interval_seconds)),
    )
    return {
        "throttled": throttled,
        "backoff_sec": backoff_sec,
        "reason": reason,
        "can_spawn": can_spawn,
        "recommended_delta": gov.get("recommended_delta", 0),
        "free_ram_gb": free_ram_gb,
        "min_ram_headroom_gb": min_ram_gb,
        "cpu_percent": cpu_percent,
        "active_worktrees": gov.get("active_worktrees", 0),
        "retry_after_sec": retry_after_sec,
        "wave_admission": wave_admission,
    }


def build_lease_health_snapshot(
    in_flight: Mapping[str, Mapping[str, Any]],
    evicted_counts: Mapping[str, int],
    last_evictions: Mapping[str, Mapping[str, Any]],
    *,
    now_mono: float,
    ttl_for_subsystem_fn: Callable[[str], float],
) -> dict[str, Any]:
    """Build a lease health snapshot dict from locked in-flight state."""
    active_leases: dict[str, dict[str, Any]] = {}
    for name, state in in_flight.items():
        t0_mono = float(state.get("t0_mono", now_mono))
        lease_ttl_s = float(state.get("lease_ttl_s", ttl_for_subsystem_fn(name)))
        lease_elapsed_s = round(max(0.0, now_mono - t0_mono), 3)
        lease_remaining_s = round(max(0.0, lease_ttl_s - lease_elapsed_s), 3)
        expired = now_mono >= float(state.get("lease_expires_mono", float("inf")))
        active_leases[name] = {
            "lease_ttl_s": round(lease_ttl_s, 3),
            "lease_elapsed_s": lease_elapsed_s,
            "lease_remaining_s": lease_remaining_s,
            "expired": expired,
            "has_process": state.get("process") is not None,
            "evicted": bool(state.get("evicted", False)),
        }
    counts_copy = dict(evicted_counts)
    evictions_copy = {k: dict(v) for k, v in last_evictions.items()}
    return {
        "active_leases": active_leases,
        "evicted_counts": counts_copy,
        "last_evictions": evictions_copy,
        "total_evicted": sum(counts_copy.values()),
    }


def is_subsystem_disabled_by_config(
    name: str,
    live_cfg: Mapping[str, Any],
) -> tuple[bool, str]:
    """Return ``(disabled, reason)`` from live ``.ops/fractalpus.json`` flags."""
    if not isinstance(live_cfg, Mapping) or not live_cfg:
        return False, ""
    autopilot_cfg = live_cfg.get("autopilot")
    auto_upgrade_cfg = live_cfg.get("auto_upgrade")
    if name == "ci_triage" and isinstance(autopilot_cfg, Mapping):
        if autopilot_cfg.get("ci_triage_v2") is False:
            return True, "autopilot.ci_triage_v2=false"
        if autopilot_cfg.get("ci_triage") is False:
            return True, "autopilot.ci_triage=false"
    if name == "downstream_auto_upgrade":
        if isinstance(auto_upgrade_cfg, Mapping) and auto_upgrade_cfg.get("enabled") is False:
            return True, "auto_upgrade.enabled=false"
        if isinstance(autopilot_cfg, Mapping) and autopilot_cfg.get("downstream_auto_upgrade") is False:
            return True, "autopilot.downstream_auto_upgrade=false"
    if isinstance(autopilot_cfg, Mapping):
        if autopilot_cfg.get(name) is False:
            return True, f"autopilot.{name}=false"
        subsystems_map = autopilot_cfg.get("subsystems")
        if isinstance(subsystems_map, Mapping) and subsystems_map.get(name) is False:
            return True, f"autopilot.subsystems.{name}=false"
    return False, ""
