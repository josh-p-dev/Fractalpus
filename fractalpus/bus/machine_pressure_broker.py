"""Machine-wide OS-pressure-governed lease broker using pure Python stdlib.

Coordinates heavy build/test workloads across concurrent worktrees on one host
using live OS free RAM, CPU headroom, and PID-checked stale-lease reclamation
backed by an atomic SQLite WAL database. No static slot caps are used.
"""

from __future__ import annotations

import ctypes
import math
import os
import platform as _platform
import random
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus.adaptive_pressure_governor import (
    AdaptivePressureGovernor,
    GovernorDecision,
    PressureTelemetry,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_DB_FILENAME = "machine_leases.sqlite3"
_BUSY_TIMEOUT_MS = 15_000
_SQLITE_TIMEOUT_SECONDS = 15.0

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS machine_leases (
    lease_id TEXT PRIMARY KEY,
    pid INTEGER NOT NULL,
    process_token TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    workload_kind TEXT NOT NULL,
    estimated_ram_mb REAL NOT NULL,
    acquired_utc TEXT NOT NULL,
    expires_utc TEXT NOT NULL,
    expires_epoch REAL NOT NULL
)
"""

_PROVIDER_COOLDOWNS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS provider_cooldowns (
    provider TEXT PRIMARY KEY,
    retry_after_until_epoch REAL NOT NULL,
    retry_after_until_utc TEXT NOT NULL,
    recent_429_count INTEGER NOT NULL DEFAULT 0,
    updated_utc TEXT NOT NULL
)
"""

_WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WINDOWS_STILL_ACTIVE = 259
_WINDOWS_ERROR_ACCESS_DENIED = 5


def _utc_iso(epoch: float | None = None) -> str:
    ts = time.time() if epoch is None else epoch
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _require_finite_non_negative(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number >= 0.0, got {value!r}")
    num = float(value)
    if not math.isfinite(num) or num < 0.0:
        raise ValueError(f"{name} must be a finite number >= 0.0, got {value!r}")
    return num


def _require_finite_positive(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number > 0.0, got {value!r}")
    num = float(value)
    if not math.isfinite(num) or num <= 0.0:
        raise ValueError(f"{name} must be a finite number > 0.0, got {value!r}")
    return num


def _require_unit_ratio(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number in [0.0, 1.0], got {value!r}")
    num = float(value)
    if not math.isfinite(num) or num < 0.0 or num > 1.0:
        raise ValueError(f"{name} must be a finite number in [0.0, 1.0], got {value!r}")
    return num


def _clamp_ratio(value: float) -> float:
    num = float(value)
    if not math.isfinite(num):
        return 1.0
    if num < 0.0:
        return 0.0
    if num > 1.0:
        return 1.0
    return num


def resolve_machine_lease_dir(env: Mapping[str, str] | None = None) -> Path:
    """Resolve the shared machine-wide lease directory."""
    source = os.environ if env is None else env
    override = source.get("FRACTALPUS_MACHINE_LEASE_DIR", "").strip()
    if override:
        return Path(override)

    if sys.platform == "win32":
        local_app_data = source.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return Path(local_app_data) / "fractalpus" / "machine_leases"
        return Path.home() / "AppData" / "Local" / "fractalpus" / "machine_leases"

    xdg_state_home = source.get("XDG_STATE_HOME", "").strip()
    if xdg_state_home:
        return Path(xdg_state_home) / "fractalpus" / "machine_leases"
    return Path.home() / ".local" / "state" / "fractalpus" / "machine_leases"


def _resolve_db_path(
    lease_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, Path]:
    resolved_dir = (
        Path(lease_dir) if lease_dir is not None else resolve_machine_lease_dir(env)
    )
    resolved_dir.mkdir(parents=True, exist_ok=True)
    return resolved_dir, resolved_dir / _DB_FILENAME


def _connect_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(db_path),
        timeout=_SQLITE_TIMEOUT_SECONDS,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(_SCHEMA_SQL)
    conn.execute(_PROVIDER_COOLDOWNS_SCHEMA_SQL)


def _normalize_provider_name(provider: str) -> str:
    return provider.strip().lower()


def record_provider_cooldown(
    provider: str,
    retry_after_seconds: float,
    *,
    lease_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    now_epoch: float | None = None,
    increment_429: bool = True,
) -> dict[str, Any]:
    """Atomically record or extend a shared provider cooldown across processes."""
    key = _normalize_provider_name(provider)
    now_ts = time.time() if now_epoch is None else float(now_epoch)
    delay = max(0.0, float(retry_after_seconds))
    candidate_until = now_ts + delay
    updated_utc = _utc_iso(now_ts)
    _, db_path = _resolve_db_path(lease_dir, env)
    with closing(_connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _ensure_schema(conn)
            row = conn.execute(
                "SELECT retry_after_until_epoch, recent_429_count "
                "FROM provider_cooldowns WHERE provider = ?",
                (key,),
            ).fetchone()
            if row is not None:
                existing_until = float(row["retry_after_until_epoch"])
                existing_count = int(row["recent_429_count"])
                until_epoch = max(existing_until, candidate_until)
                new_count = existing_count + (1 if increment_429 else 0)
            else:
                until_epoch = candidate_until
                new_count = 1 if increment_429 else 0
            until_utc = _utc_iso(until_epoch)
            conn.execute(
                "INSERT INTO provider_cooldowns ("
                "provider, retry_after_until_epoch, retry_after_until_utc, "
                "recent_429_count, updated_utc"
                ") VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(provider) DO UPDATE SET "
                "retry_after_until_epoch = excluded.retry_after_until_epoch, "
                "retry_after_until_utc = excluded.retry_after_until_utc, "
                "recent_429_count = excluded.recent_429_count, "
                "updated_utc = excluded.updated_utc",
                (key, until_epoch, until_utc, new_count, updated_utc),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {
        "provider": key,
        "retry_after_until_epoch": until_epoch,
        "retry_after_until_utc": until_utc,
        "retry_after_seconds": max(0.0, until_epoch - now_ts),
        "recent_429_count": new_count,
        "updated_utc": updated_utc,
    }


def get_provider_cooldown(
    provider: str,
    *,
    lease_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Read the shared cooldown state for a single normalized provider."""
    key = _normalize_provider_name(provider)
    now_ts = time.time() if now_epoch is None else float(now_epoch)
    _, db_path = _resolve_db_path(lease_dir, env)
    with closing(_connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _ensure_schema(conn)
            row = conn.execute(
                "SELECT provider, retry_after_until_epoch, retry_after_until_utc, "
                "recent_429_count, updated_utc "
                "FROM provider_cooldowns WHERE provider = ?",
                (key,),
            ).fetchone()
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    if row is None:
        return {
            "provider": key,
            "active": False,
            "retry_after_until_epoch": 0.0,
            "retry_after_until_utc": "",
            "retry_after_seconds": 0.0,
            "recent_429_count": 0,
            "updated_utc": "",
        }
    until_epoch = float(row["retry_after_until_epoch"])
    remaining = max(0.0, until_epoch - now_ts)
    return {
        "provider": key,
        "active": remaining > 0.0,
        "retry_after_until_epoch": until_epoch,
        "retry_after_until_utc": str(row["retry_after_until_utc"]),
        "retry_after_seconds": remaining,
        "recent_429_count": int(row["recent_429_count"]),
        "updated_utc": str(row["updated_utc"]),
    }


def get_all_provider_cooldowns(
    *,
    lease_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    now_epoch: float | None = None,
    active_only: bool = False,
) -> dict[str, dict[str, Any]]:
    """Read shared cooldown states for all recorded providers."""
    now_ts = time.time() if now_epoch is None else float(now_epoch)
    _, db_path = _resolve_db_path(lease_dir, env)
    with closing(_connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _ensure_schema(conn)
            rows = conn.execute(
                "SELECT provider, retry_after_until_epoch, retry_after_until_utc, "
                "recent_429_count, updated_utc FROM provider_cooldowns"
            ).fetchall()
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = str(row["provider"])
        until_epoch = float(row["retry_after_until_epoch"])
        remaining = max(0.0, until_epoch - now_ts)
        active = remaining > 0.0
        if active_only and not active:
            continue
        result[key] = {
            "provider": key,
            "active": active,
            "retry_after_until_epoch": until_epoch,
            "retry_after_until_utc": str(row["retry_after_until_utc"]),
            "retry_after_seconds": remaining,
            "recent_429_count": int(row["recent_429_count"]),
            "updated_utc": str(row["updated_utc"]),
        }
    return result


def clear_provider_cooldown(
    provider: str,
    *,
    lease_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Atomically clear a shared provider cooldown entry."""
    key = _normalize_provider_name(provider)
    _, db_path = _resolve_db_path(lease_dir, env)
    with closing(_connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _ensure_schema(conn)
            cur = conn.execute(
                "DELETE FROM provider_cooldowns WHERE provider = ?",
                (key,),
            )
            cleared = cur.rowcount > 0
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {
        "ok": True,
        "provider": key,
        "cleared": bool(cleared),
    }


def _sample_windows_memory_mb() -> tuple[float, float]:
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
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return 0.0, 0.0
    bytes_per_mb = 1024.0 * 1024.0
    return (
        float(status.ullTotalPhys) / bytes_per_mb,
        float(status.ullAvailPhys) / bytes_per_mb,
    )


def _sample_windows_cpu_busy_ratio(cpu_sample_seconds: float) -> float:
    class _FileTime(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", ctypes.c_ulong),
            ("dwHighDateTime", ctypes.c_ulong),
        ]

    def _to_int(ft: _FileTime) -> int:
        return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    idle1, kernel1, user1 = _FileTime(), _FileTime(), _FileTime()
    if not kernel32.GetSystemTimes(
        ctypes.byref(idle1), ctypes.byref(kernel1), ctypes.byref(user1)
    ):
        return 0.0

    sample_wait = max(0.0, float(cpu_sample_seconds))
    if sample_wait > 0.0:
        time.sleep(sample_wait)

    idle2, kernel2, user2 = _FileTime(), _FileTime(), _FileTime()
    if not kernel32.GetSystemTimes(
        ctypes.byref(idle2), ctypes.byref(kernel2), ctypes.byref(user2)
    ):
        return 0.0

    idle_delta = _to_int(idle2) - _to_int(idle1)
    total_delta = (_to_int(kernel2) - _to_int(kernel1)) + (
        _to_int(user2) - _to_int(user1)
    )
    if total_delta <= 0:
        return 0.0
    busy_delta = total_delta - idle_delta
    return _clamp_ratio(busy_delta / total_delta)


def _sample_linux_memory_mb() -> tuple[float, float]:
    meminfo_path = Path("/proc/meminfo")
    if not meminfo_path.is_file():
        return 0.0, 0.0
    values_kb: dict[str, float] = {}
    for line in meminfo_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        parts = line.split(":")
        if len(parts) != 2:
            continue
        key = parts[0].strip()
        num_tokens = parts[1].strip().split()
        if not num_tokens:
            continue
        try:
            values_kb[key] = float(num_tokens[0])
        except ValueError:
            continue
    total_kb = values_kb.get("MemTotal", 0.0)
    avail_kb = values_kb.get("MemAvailable")
    if avail_kb is None:
        avail_kb = (
            values_kb.get("MemFree", 0.0)
            + values_kb.get("Buffers", 0.0)
            + values_kb.get("Cached", 0.0)
        )
    return total_kb / 1024.0, avail_kb / 1024.0


def _sample_darwin_memory_mb() -> tuple[float, float]:
    total_mb = 0.0
    avail_mb = 0.0
    try:
        out = subprocess.check_output(
            ["sysctl", "-n", "hw.memsize"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            **windows_silent_subprocess_kwargs(),
        ).strip()
        total_mb = float(int(out)) / (1024.0 * 1024.0)
    except (OSError, subprocess.SubprocessError, ValueError):
        total_mb = 0.0

    try:
        vm_out = subprocess.check_output(
            ["vm_stat"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
            **windows_silent_subprocess_kwargs(),
        )
        page_size = 4096.0
        ps_match = re.search(r"page size of (\d+) bytes", vm_out)
        if ps_match:
            page_size = float(int(ps_match.group(1)))
        free_pages = 0.0
        for label in ("Pages free", "Pages inactive", "Pages speculative"):
            m = re.search(rf"{re.escape(label)}:\s+(\d+)\.", vm_out)
            if m:
                free_pages += float(int(m.group(1)))
        avail_mb = (free_pages * page_size) / (1024.0 * 1024.0)
    except (OSError, subprocess.SubprocessError, ValueError):
        avail_mb = 0.0

    return total_mb, avail_mb


def _sample_posix_cpu_busy_ratio(cpu_count: int) -> float:
    if hasattr(os, "getloadavg") and cpu_count > 0:
        try:
            load1, _, _ = os.getloadavg()
            return _clamp_ratio(float(load1) / float(cpu_count))
        except OSError:
            return 0.0
    return 0.0


def sample_machine_pressure(*, cpu_sample_seconds: float = 0.05) -> dict[str, Any]:
    """Sample live OS memory and CPU pressure using pure Python stdlib."""
    sample_wait = _require_finite_non_negative("cpu_sample_seconds", cpu_sample_seconds)
    cpu_count = max(1, int(os.cpu_count() or 1))
    if sys.platform == "win32":
        total_ram_mb, avail_ram_mb = _sample_windows_memory_mb()
        cpu_busy_ratio = _sample_windows_cpu_busy_ratio(sample_wait)
    elif sys.platform == "darwin":
        total_ram_mb, avail_ram_mb = _sample_darwin_memory_mb()
        cpu_busy_ratio = _sample_posix_cpu_busy_ratio(cpu_count)
    else:
        total_ram_mb, avail_ram_mb = _sample_linux_memory_mb()
        cpu_busy_ratio = _sample_posix_cpu_busy_ratio(cpu_count)

    raw_total = float(total_ram_mb)
    raw_avail = float(avail_ram_mb)
    total_ram_mb = max(0.0, raw_total) if math.isfinite(raw_total) else 0.0
    if not math.isfinite(raw_avail):
        avail_ram_mb = 0.0
    else:
        avail_ram_mb = (
            max(0.0, min(total_ram_mb, raw_avail))
            if total_ram_mb > 0.0
            else max(0.0, raw_avail)
        )
    free_ram_ratio = _clamp_ratio(avail_ram_mb / total_ram_mb) if total_ram_mb > 0.0 else 0.0

    return {
        "total_ram_mb": total_ram_mb,
        "avail_ram_mb": avail_ram_mb,
        "free_ram_ratio": free_ram_ratio,
        "cpu_busy_ratio": _clamp_ratio(cpu_busy_ratio),
        "cpu_count": cpu_count,
        "platform": _platform.platform(),
        "sampled_utc": _utc_iso(),
    }


def _is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(
            _WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION,
            False,
            int(pid),
        )
        if not handle:
            err = ctypes.get_last_error()
            if err == _WINDOWS_ERROR_ACCESS_DENIED:
                return True
            get_last_error = getattr(kernel32, "GetLastError", None)
            return bool(
                callable(get_last_error)
                and get_last_error() == _WINDOWS_ERROR_ACCESS_DENIED
            )
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return int(exit_code.value) == _WINDOWS_STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _reclaim_in_tx(
    conn: sqlite3.Connection,
    *,
    now_epoch: float,
    pid_alive_fn: Callable[[int], bool],
) -> tuple[list[str], list[dict[str, Any]]]:
    rows = conn.execute(
        "SELECT lease_id, pid, process_token, repo_root, workload_kind, "
        "estimated_ram_mb, acquired_utc, expires_utc, expires_epoch "
        "FROM machine_leases"
    ).fetchall()
    reclaimed_ids: list[str] = []
    active_rows: list[dict[str, Any]] = []
    for row in rows:
        lease_id = str(row["lease_id"])
        try:
            pid = int(row["pid"])
            expires_epoch = float(row["expires_epoch"])
            est_ram = float(row["estimated_ram_mb"])
        except (TypeError, ValueError):
            reclaimed_ids.append(lease_id)
            continue
        if (
            pid <= 0
            or not math.isfinite(expires_epoch)
            or not math.isfinite(est_ram)
            or est_ram < 0.0
            or now_epoch >= expires_epoch
            or not pid_alive_fn(pid)
        ):
            reclaimed_ids.append(lease_id)
        else:
            active_rows.append(dict(row))
    if reclaimed_ids:
        conn.executemany(
            "DELETE FROM machine_leases WHERE lease_id = ?",
            [(lid,) for lid in reclaimed_ids],
        )
    return reclaimed_ids, active_rows


def reclaim_dead_leases(
    lease_dir: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    pid_alive_fn: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Reclaim expired leases and leases belonging to dead PIDs."""
    _, db_path = _resolve_db_path(lease_dir, env)
    alive_check = _is_pid_alive if pid_alive_fn is None else pid_alive_fn
    with closing(_connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _ensure_schema(conn)
            reclaimed_ids, active_rows = _reclaim_in_tx(
                conn,
                now_epoch=time.time(),
                pid_alive_fn=alive_check,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {
        "reclaimed_count": len(reclaimed_ids),
        "reclaimed_lease_ids": reclaimed_ids,
        "remaining_count": len(active_rows),
    }


def inspect_machine_pressure(
    lease_dir: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    pressure_sampler: Callable[[], Mapping[str, Any]] | None = None,
    pid_alive_fn: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Reclaim stale leases, sample OS pressure, and compute effective headroom."""
    resolved_dir, db_path = _resolve_db_path(lease_dir, env)
    sampler = sample_machine_pressure if pressure_sampler is None else pressure_sampler
    alive_check = _is_pid_alive if pid_alive_fn is None else pid_alive_fn

    with closing(_connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _ensure_schema(conn)
            reclaimed_ids, active_rows = _reclaim_in_tx(
                conn,
                now_epoch=time.time(),
                pid_alive_fn=alive_check,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    pressure = dict(sampler())
    try:
        raw_total = float(pressure.get("total_ram_mb", 0.0))
    except (TypeError, ValueError):
        raw_total = 0.0
    try:
        raw_avail = float(pressure.get("avail_ram_mb", 0.0))
    except (TypeError, ValueError):
        raw_avail = 0.0
    try:
        raw_cpu = float(pressure.get("cpu_busy_ratio", 0.0))
    except (TypeError, ValueError):
        raw_cpu = 1.0
    total_ram_mb = max(0.0, raw_total) if math.isfinite(raw_total) else 0.0
    if not math.isfinite(raw_avail):
        avail_ram_mb = 0.0
    else:
        avail_ram_mb = (
            max(0.0, min(total_ram_mb, raw_avail))
            if total_ram_mb > 0.0
            else max(0.0, raw_avail)
        )
    cpu_busy_ratio = _clamp_ratio(raw_cpu)
    reserved_ram_mb = sum(
        float(r["estimated_ram_mb"])
        for r in active_rows
        if math.isfinite(float(r["estimated_ram_mb"])) and float(r["estimated_ram_mb"]) >= 0.0
    )
    effective_avail_ram_mb = max(0.0, avail_ram_mb - reserved_ram_mb)
    effective_free_ram_ratio = (
        _clamp_ratio(effective_avail_ram_mb / total_ram_mb) if total_ram_mb > 0.0 else 0.0
    )

    result = dict(pressure)
    result["total_ram_mb"] = total_ram_mb
    result["avail_ram_mb"] = avail_ram_mb
    result["cpu_busy_ratio"] = cpu_busy_ratio
    result.update(
        {
            "active_leases": active_rows,
            "active_lease_count": len(active_rows),
            "reserved_ram_mb": reserved_ram_mb,
            "effective_avail_ram_mb": effective_avail_ram_mb,
            "effective_free_ram_ratio": effective_free_ram_ratio,
            "reclaimed_count": len(reclaimed_ids),
            "lease_dir": str(resolved_dir),
        }
    )
    return result


def evaluate_machine_backpressure(
    *,
    requested_concurrency: int = 1,
    estimated_ram_per_worker_mb: float = 0.0,
    latency_ms: float = 0.0,
    recent_429_count: int = 0,
    retry_after_seconds: float = 0.0,
    provider: str | None = None,
    governor: AdaptivePressureGovernor | None = None,
    lease_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    pressure_sampler: Callable[[], Mapping[str, Any]] | None = None,
    pid_alive_fn: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Sample live OS pressure and evaluate adaptive backpressure guidance."""
    snapshot = inspect_machine_pressure(
        lease_dir=lease_dir,
        env=env,
        pressure_sampler=pressure_sampler,
        pid_alive_fn=pid_alive_fn,
    )
    provider_cooldown: dict[str, Any] | None = None
    shared_429_count = 0
    shared_retry_after_seconds = 0.0
    if provider is not None:
        provider_cooldown = get_provider_cooldown(
            provider,
            lease_dir=lease_dir,
            env=env,
        )
        shared_429_count = int(provider_cooldown.get("recent_429_count", 0))
        shared_retry_after_seconds = float(
            provider_cooldown.get("retry_after_seconds", 0.0)
        )
    effective_recent_429 = max(recent_429_count, shared_429_count)
    effective_retry_after = max(retry_after_seconds, shared_retry_after_seconds)
    active_governor = AdaptivePressureGovernor() if governor is None else governor
    telemetry = PressureTelemetry(
        total_ram_mb=float(snapshot.get("total_ram_mb", 0.0)),
        avail_ram_mb=float(snapshot.get("effective_avail_ram_mb", 0.0)),
        cpu_busy_ratio=float(snapshot.get("cpu_busy_ratio", 0.0)),
        estimated_ram_per_worker_mb=estimated_ram_per_worker_mb,
        latency_ms=latency_ms,
        recent_429_count=effective_recent_429,
        retry_after_seconds=effective_retry_after,
    )
    decision: GovernorDecision = active_governor.evaluate(
        telemetry,
        requested_concurrency=requested_concurrency,
    )
    result: dict[str, Any] = {
        "ok": True,
        "decision": decision.to_dict(),
        "telemetry": telemetry.to_dict(),
        "pressure": snapshot,
    }
    if provider_cooldown is not None:
        result["provider_cooldown"] = provider_cooldown
    return result


def acquire_machine_lease(
    workload_kind: str,
    *,
    repo_root: str | Path | None = None,
    estimated_ram_mb: float = 512.0,
    ttl_seconds: float = 600.0,
    timeout_seconds: float = 30.0,
    min_free_ram_ratio: float = 0.10,
    max_cpu_busy_ratio: float = 0.95,
    lease_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    pressure_sampler: Callable[[], Mapping[str, Any]] | None = None,
    pid_alive_fn: Callable[[int], bool] | None = None,
    pid: int | None = None,
    process_token: str | None = None,
    governor: AdaptivePressureGovernor | None = None,
) -> dict[str, Any]:
    """Acquire a machine-wide workload lease when live OS headroom permits."""
    _, db_path = _resolve_db_path(lease_dir, env)
    sampler = sample_machine_pressure if pressure_sampler is None else pressure_sampler
    alive_check = _is_pid_alive if pid_alive_fn is None else pid_alive_fn
    if pid is None:
        owner_pid = os.getpid()
    else:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise ValueError(f"pid must be a positive integer, got {pid!r}")
        owner_pid = pid
    owner_token = (
        f"{owner_pid}:{uuid.uuid4().hex}" if process_token is None else str(process_token)
    )
    resolved_repo_root = (
        str(Path(repo_root)) if repo_root is not None else os.getcwd()
    )
    est_ram = _require_finite_non_negative("estimated_ram_mb", estimated_ram_mb)
    ttl = _require_finite_positive("ttl_seconds", ttl_seconds)
    timeout = _require_finite_non_negative("timeout_seconds", timeout_seconds)
    min_free_ratio = _require_unit_ratio("min_free_ram_ratio", min_free_ram_ratio)
    max_cpu_ratio = _require_unit_ratio("max_cpu_busy_ratio", max_cpu_busy_ratio)

    active_governor = (
        AdaptivePressureGovernor(
            min_free_ram_ratio=min_free_ratio,
            high_cpu_busy_ratio=max_cpu_ratio,
        )
        if governor is None
        else governor
    )
    start_mono = time.monotonic()
    deadline = start_mono + timeout
    backoff = 0.05
    attempts = 0

    last_effective_avail = 0.0
    last_reserved_ram = 0.0
    last_cpu_busy = 0.0
    last_decision: GovernorDecision | None = None

    while True:
        attempts += 1
        now_epoch = time.time()
        with closing(_connect_db(db_path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _ensure_schema(conn)
                _, active_rows = _reclaim_in_tx(
                    conn,
                    now_epoch=now_epoch,
                    pid_alive_fn=alive_check,
                )
                reserved_ram_mb = sum(float(r["estimated_ram_mb"]) for r in active_rows)
                pressure = dict(sampler())
                try:
                    raw_total_ram = float(pressure.get("total_ram_mb", 0.0))
                    raw_avail_ram = float(pressure.get("avail_ram_mb", 0.0))
                    raw_cpu_busy = float(pressure.get("cpu_busy_ratio", 0.0))
                except (TypeError, ValueError):
                    raw_total_ram = float("nan")
                    raw_avail_ram = float("nan")
                    raw_cpu_busy = float("nan")
                sample_finite = (
                    math.isfinite(raw_total_ram)
                    and math.isfinite(raw_avail_ram)
                    and math.isfinite(raw_cpu_busy)
                )
                total_ram_mb = max(0.0, raw_total_ram) if math.isfinite(raw_total_ram) else 0.0
                if not math.isfinite(raw_avail_ram):
                    avail_ram_mb = 0.0
                else:
                    avail_ram_mb = (
                        max(0.0, min(total_ram_mb, raw_avail_ram))
                        if total_ram_mb > 0.0
                        else max(0.0, raw_avail_ram)
                    )
                cpu_busy_ratio = _clamp_ratio(raw_cpu_busy)

                effective_avail_ram_mb = max(0.0, avail_ram_mb - reserved_ram_mb)
                post_acquire_avail_ram_mb = effective_avail_ram_mb - est_ram
                post_ratio_ok = (
                    (post_acquire_avail_ram_mb / total_ram_mb) >= min_free_ratio
                    if total_ram_mb > 0.0
                    else True
                )
                telemetry = PressureTelemetry(
                    total_ram_mb=total_ram_mb,
                    avail_ram_mb=effective_avail_ram_mb,
                    cpu_busy_ratio=cpu_busy_ratio,
                    estimated_ram_per_worker_mb=est_ram,
                    latency_ms=float(pressure.get("latency_ms", 0.0) or 0.0),
                    recent_429_count=int(pressure.get("recent_429_count", 0) or 0),
                    retry_after_seconds=float(pressure.get("retry_after_seconds", 0.0) or 0.0),
                )
                decision = active_governor.evaluate(
                    telemetry,
                    requested_concurrency=1,
                )
                last_decision = decision
                admitted = (
                    sample_finite
                    and effective_avail_ram_mb >= est_ram
                    and post_ratio_ok
                    and cpu_busy_ratio <= max_cpu_ratio
                    and decision.retry_after_seconds <= 0.0
                )

                last_effective_avail = effective_avail_ram_mb
                last_reserved_ram = reserved_ram_mb
                last_cpu_busy = cpu_busy_ratio

                if admitted:
                    lease_id = f"ml-{uuid.uuid4().hex}"
                    acquired_utc = _utc_iso(now_epoch)
                    expires_epoch = now_epoch + ttl
                    expires_utc = _utc_iso(expires_epoch)
                    conn.execute(
                        "INSERT INTO machine_leases ("
                        "lease_id, pid, process_token, repo_root, workload_kind, "
                        "estimated_ram_mb, acquired_utc, expires_utc, expires_epoch"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            lease_id,
                            owner_pid,
                            owner_token,
                            resolved_repo_root,
                            str(workload_kind),
                            est_ram,
                            acquired_utc,
                            expires_utc,
                            expires_epoch,
                        ),
                    )
                    conn.execute("COMMIT")
                    waited_seconds = max(0.0, time.monotonic() - start_mono)
                    return {
                        "ok": True,
                        "acquired": True,
                        "lease_id": lease_id,
                        "pid": owner_pid,
                        "repo_root": resolved_repo_root,
                        "workload_kind": str(workload_kind),
                        "estimated_ram_mb": est_ram,
                        "acquired_utc": acquired_utc,
                        "expires_utc": expires_utc,
                        "waited_seconds": waited_seconds,
                        "attempts": attempts,
                        "effective_avail_ram_mb": effective_avail_ram_mb,
                        "reserved_ram_mb": reserved_ram_mb,
                        "governor_decision": decision.to_dict(),
                    }

                conn.execute("ROLLBACK")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            waited_seconds = max(0.0, time.monotonic() - start_mono)
            return {
                "ok": False,
                "acquired": False,
                "reason": "pressure_timeout",
                "waited_seconds": waited_seconds,
                "attempts": attempts,
                "effective_avail_ram_mb": last_effective_avail,
                "reserved_ram_mb": last_reserved_ram,
                "cpu_busy_ratio": last_cpu_busy,
                "governor_decision": (
                    last_decision.to_dict() if last_decision is not None else None
                ),
            }

        jitter = random.uniform(0.8, 1.2)
        gov_backoff = (
            max(last_decision.retry_after_seconds, last_decision.backoff_seconds)
            if last_decision is not None
            else 0.0
        )
        sleep_step = min(remaining, 1.0, max(backoff * jitter, gov_backoff))
        time.sleep(max(0.0, sleep_step))
        backoff = min(1.0, backoff * 2.0)


def release_machine_lease(
    lease_id: str,
    *,
    lease_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Atomically release a machine pressure lease by lease_id."""
    _, db_path = _resolve_db_path(lease_dir, env)
    with closing(_connect_db(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _ensure_schema(conn)
            cur = conn.execute(
                "DELETE FROM machine_leases WHERE lease_id = ?",
                (str(lease_id),),
            )
            deleted = cur.rowcount > 0
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {
        "ok": True,
        "released": bool(deleted),
        "lease_id": str(lease_id),
    }


@contextmanager
def machine_pressure_lease(
    workload_kind: str,
    *,
    repo_root: str | Path | None = None,
    estimated_ram_mb: float = 512.0,
    ttl_seconds: float = 600.0,
    timeout_seconds: float = 30.0,
    min_free_ram_ratio: float = 0.10,
    max_cpu_busy_ratio: float = 0.95,
    lease_dir: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    pressure_sampler: Callable[[], Mapping[str, Any]] | None = None,
    pid_alive_fn: Callable[[int], bool] | None = None,
    pid: int | None = None,
    process_token: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Context manager acquiring and releasing a machine pressure lease."""
    lease = acquire_machine_lease(
        workload_kind,
        repo_root=repo_root,
        estimated_ram_mb=estimated_ram_mb,
        ttl_seconds=ttl_seconds,
        timeout_seconds=timeout_seconds,
        min_free_ram_ratio=min_free_ram_ratio,
        max_cpu_busy_ratio=max_cpu_busy_ratio,
        lease_dir=lease_dir,
        env=env,
        pressure_sampler=pressure_sampler,
        pid_alive_fn=pid_alive_fn,
        pid=pid,
        process_token=process_token,
    )
    if not lease.get("acquired"):
        raise TimeoutError(
            f"Timed out acquiring machine pressure lease for {workload_kind!r}: {lease}"
        )
    try:
        yield lease
    finally:
        release_machine_lease(
            lease["lease_id"],
            lease_dir=lease_dir,
            env=env,
        )


__all__ = [
    "acquire_machine_lease",
    "clear_provider_cooldown",
    "evaluate_machine_backpressure",
    "get_all_provider_cooldowns",
    "get_provider_cooldown",
    "inspect_machine_pressure",
    "machine_pressure_lease",
    "reclaim_dead_leases",
    "record_provider_cooldown",
    "release_machine_lease",
    "resolve_machine_lease_dir",
    "sample_machine_pressure",
]
