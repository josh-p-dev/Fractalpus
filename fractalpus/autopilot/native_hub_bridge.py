"""Thin fail-closed Python bridge for the native Blood Unified Multi-Repo Autopilot Hub.

Invokes the native ``autopilot_hub`` binary (``hub-tick`` and ``lease-eval``)
with JSON over stdin/stdout, strictly validates responses (rejecting NaN/Infinity
and schema mismatches), and fails closed to a 100%-parity pure-Python reference
implementation when the binary is disabled, missing, times out, fails, or
returns invalid JSON.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.autopilot.multi_repo_hub import get_process_rss_mb
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0"
NATIVE_BACKEND = "native_blood_s0"
FALLBACK_BACKEND = "python_fallback"
NATIVE_DAEMON_ENGINE = "native_blood"
PYTHON_FALLBACK_ENGINE = "python_fallback"
ENV_HUB_BIN = "FRACTALPUS_AUTOPILOT_HUB_BIN"
ENV_NATIVE_DAEMON_BIN = "FRACTALPUS_NATIVE_DAEMON_BIN"
ENV_PYTHON_HUB = "FRACTALPUS_AUTOPILOT_PYTHON_HUB"
DEFAULT_HUB_POLL_INTERVAL_SEC = 5.0
_SHA256_CHUNK_SIZE = 65536

_RETIRED_SHIFT_STATUSES: frozenset[str] = frozenset(
    {"retired", "archived", "completed", "closed", "done"}
)
_PROTECTED_SHIFT_STATUSES: frozenset[str] = frozenset(
    {
        "waiting_for_children",
        "standing_by",
        "done",
        "retired",
        "archived",
        "completed",
        "closed",
    }
)


def _is_existing_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _file_sha256(path: Path | None) -> str | None:
    if path is None:
        return None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            while chunk := fh.read(_SHA256_CHUNK_SIZE):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"disallowed JSON constant: {value}")


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def resolve_autopilot_hub_bin(
    native_bin: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Resolve the native ``autopilot_hub`` binary path.

    Resolution order:
    1. Explicit ``native_bin`` argument (fail-closed: returns ``None`` if missing).
    2. ``FRACTALPUS_AUTOPILOT_HUB_BIN`` environment variable override.
    3. ``<repo_root>/native/autopilot_hub/target/release/autopilot_hub(.exe)``.
    """
    if native_bin is not None:
        candidate = Path(native_bin).expanduser()
        return candidate if _is_existing_file(candidate) else None

    env_raw = os.environ.get(ENV_HUB_BIN, "").strip()
    if env_raw:
        candidate = Path(env_raw).expanduser()
        return candidate if _is_existing_file(candidate) else None

    root = (
        Path(repo_root).expanduser().resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )
    exe_name = "autopilot_hub.exe" if os.name == "nt" else "autopilot_hub"
    candidate = root / "native" / "autopilot_hub" / "target" / "release" / exe_name
    return candidate if _is_existing_file(candidate) else None


def is_python_hub_opt_out(python_hub: bool = False) -> bool:
    """Return True if the caller explicitly opted out of the native Blood daemon."""
    if python_hub:
        return True
    raw = os.environ.get(ENV_PYTHON_HUB, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _parse_semver_key(name: str) -> tuple[int, ...] | None:
    cleaned = str(name or "").strip().lstrip("vV")
    if not cleaned:
        return None
    parts: list[int] = []
    for seg in cleaned.split("."):
        if not seg.isdigit():
            return None
        parts.append(int(seg))
    return tuple(parts) if parts else None


def _iter_user_config_native_bins(exe_names: tuple[str, ...]) -> list[Path]:
    """Return existing native daemon binaries under user-config bin root, newest semver first."""
    env_bin_dir = os.environ.get("FRACTALPUS_NATIVE_BIN_DIR", "").strip()
    bin_root = (
        Path(env_bin_dir).expanduser()
        if env_bin_dir
        else Path.home() / ".config" / "fractalpus" / "bin"
    )
    if not bin_root.is_dir():
        return []

    versioned: list[tuple[tuple[int, ...], Path]] = []
    try:
        for entry in bin_root.iterdir():
            if not entry.is_dir():
                continue
            key = _parse_semver_key(entry.name)
            if key is not None:
                versioned.append((key, entry))
    except OSError:
        return []

    versioned.sort(key=lambda item: item[0], reverse=True)
    candidates: list[Path] = []
    for _key, ver_dir in versioned:
        for name in exe_names:
            cand = ver_dir / name
            if _is_existing_file(cand):
                candidates.append(cand)
    for name in exe_names:
        cand = bin_root / name
        if _is_existing_file(cand):
            candidates.append(cand)
    return candidates


def resolve_native_daemon_bin(
    native_bin: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> Path | None:
    """Resolve the native Blood daemon binary (``fractalpus-nativew.exe`` / ``fractalpus-native``).

    Resolution order:
    1. Explicit ``native_bin`` argument (fail-closed: returns ``None`` if missing).
    2. ``FRACTALPUS_NATIVE_DAEMON_BIN`` environment variable override.
    3. ``<repo_root>/fractalpus-native/target/release/<bin>``.
    4. User-config native bin root (``FRACTALPUS_NATIVE_BIN_DIR`` or
       ``~/.config/fractalpus/bin``), preferring the newest installed semver subdir.
    5. ``PATH`` lookup via ``shutil.which``.
    """
    if native_bin is not None:
        candidate = Path(native_bin).expanduser()
        return candidate if _is_existing_file(candidate) else None

    env_raw = os.environ.get(ENV_NATIVE_DAEMON_BIN, "").strip()
    if env_raw:
        candidate = Path(env_raw).expanduser()
        return candidate if _is_existing_file(candidate) else None

    root = (
        Path(repo_root).expanduser().resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )
    exe_names = (
        ("fractalpus-nativew.exe", "fractalpus-native.exe")
        if os.name == "nt"
        else ("fractalpus-native",)
    )
    release_dir = root / "fractalpus-native" / "target" / "release"
    for name in exe_names:
        candidate = release_dir / name
        if _is_existing_file(candidate):
            return candidate
    for candidate in _iter_user_config_native_bins(exe_names):
        return candidate
    for name in exe_names:
        found = shutil.which(name)
        if found:
            candidate = Path(found)
            if _is_existing_file(candidate):
                return candidate
    return None


def probe_native_hub_run_support(
    binary_path: Path,
    *,
    timeout_sec: float = 5.0,
) -> tuple[bool, str | None]:
    """Probe whether ``binary_path`` supports ``autopilot hub-run``."""
    try:
        proc = subprocess.run(
            [str(binary_path), "autopilot", "hub-run", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.1, float(timeout_sec)),
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return False, "probe_timeout"
    except OSError as exc:
        return False, f"probe_os_error:{type(exc).__name__}"

    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
    if "unknown_subcommand" in combined or "unrecognized" in combined:
        return False, "unsupported_subcommand"
    if proc.returncode != 0:
        return False, f"probe_nonzero_exit:{proc.returncode}"
    return True, None


def select_hub_daemon_engine(
    *,
    python_hub: bool = True,
    native_bin: str | Path | None = None,
    repo_root: str | Path | None = None,
    timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """Select Python MultiRepoAutopilotHub (default, unstarved) or native Blood daemon."""
    spawn_kwargs = windows_silent_subprocess_kwargs()
    env_python = os.environ.get(ENV_PYTHON_HUB, "").strip().lower()
    explicit_native = env_python in {"0", "false", "no", "off"}
    if not explicit_native and is_python_hub_opt_out(python_hub):
        return {
            "engine": PYTHON_FALLBACK_ENGINE,
            "used_native": False,
            "binary_path": None,
            "fallback_reason": "python_hub_default_unstarved",
            "spawn_kwargs": spawn_kwargs,
        }

    resolved = resolve_native_daemon_bin(native_bin=native_bin, repo_root=repo_root)
    if resolved is None:
        return {
            "engine": PYTHON_FALLBACK_ENGINE,
            "used_native": False,
            "binary_path": None,
            "fallback_reason": "binary_not_found",
            "spawn_kwargs": spawn_kwargs,
        }

    supported, probe_err = probe_native_hub_run_support(resolved, timeout_sec=timeout_sec)
    if not supported:
        return {
            "engine": PYTHON_FALLBACK_ENGINE,
            "used_native": False,
            "binary_path": str(resolved),
            "fallback_reason": probe_err or "unsupported_subcommand",
            "spawn_kwargs": spawn_kwargs,
        }

    return {
        "engine": NATIVE_DAEMON_ENGINE,
        "used_native": True,
        "binary_path": str(resolved),
        "fallback_reason": None,
        "spawn_kwargs": spawn_kwargs,
    }


def _normalize_cmd_tokens(cmdline: Any) -> list[str]:
    if isinstance(cmdline, (list, tuple)):
        return [str(tok).strip().lower() for tok in cmdline if str(tok).strip()]
    if isinstance(cmdline, str):
        return [tok.strip().lower() for tok in cmdline.split() if tok.strip()]
    return []


def _is_native_hub_exe_token(token: str) -> bool:
    stem = Path(token.strip().strip('"').strip("'")).name.lower()
    return stem in {
        "fractalpus-native",
        "fractalpus-native.exe",
        "fractalpus-nativew",
        "fractalpus-nativew.exe",
    }


def _is_matching_native_hub_lock(inspection: Any) -> bool:
    """Return True when a live Pure-Blood Hub PID mismatches only due to short lock cmdline."""
    if not getattr(inspection, "alive", False) or getattr(inspection, "pid", None) is None:
        return False
    data = getattr(inspection, "data", None)
    if not isinstance(data, Mapping):
        return False
    if str(data.get("engine") or "").strip().lower() != NATIVE_DAEMON_ENGINE:
        return False
    live_identity = getattr(inspection, "live_identity", None)
    live_tokens = _normalize_cmd_tokens(getattr(live_identity, "cmdline", None))
    if not live_tokens:
        return False
    has_exe = any(_is_native_hub_exe_token(tok) for tok in live_tokens)
    has_autopilot = "autopilot" in live_tokens
    has_hub_run = "hub-run" in live_tokens
    if not (has_exe and has_autopilot and has_hub_run):
        return False
    lock_tokens = _normalize_cmd_tokens(data.get("cmdline"))
    if not lock_tokens:
        return True
    return all(
        _is_native_hub_exe_token(tok) or tok in live_tokens
        for tok in lock_tokens
    )


def inspect_hub_pid_lock(
    pid_path: Path | str,
    *,
    pid_alive_fn: Any | None = None,
    identity_fn: Any | None = None,
) -> dict[str, Any]:
    """Inspect a hub PID lockfile while recognizing live Pure-Blood Hub short cmdline markers."""
    from fractalpus.autopilot.cross_os_proc import inspect_pid_lock

    inspection = inspect_pid_lock(
        pid_path,
        pid_alive_fn=pid_alive_fn,
        identity_fn=identity_fn,
    )
    data = dict(inspection.data) if isinstance(inspection.data, Mapping) else {}
    if inspection.is_active:
        return {
            "active": True,
            "pid": int(inspection.pid) if inspection.pid is not None else None,
            "engine": str(data.get("engine") or "") or None,
            "status": "active",
            "reason": str(inspection.reason or "none"),
            "data": data,
            "live_identity": inspection.live_identity,
        }
    if inspection.status == "pid_reused_cmdline_mismatch" and _is_matching_native_hub_lock(
        inspection
    ):
        return {
            "active": True,
            "pid": int(inspection.pid) if inspection.pid is not None else None,
            "engine": NATIVE_DAEMON_ENGINE,
            "status": "active",
            "reason": "native_blood_marker_match",
            "data": data,
            "live_identity": inspection.live_identity,
        }
    return {
        "active": False,
        "pid": None,
        "engine": None,
        "status": str(inspection.status),
        "reason": str(inspection.reason),
        "data": data,
        "live_identity": inspection.live_identity,
    }


def reclaim_stale_hub_pid_lock(
    pid_path: Path | str,
    *,
    pid_alive_fn: Any | None = None,
    identity_fn: Any | None = None,
) -> dict[str, Any]:
    """Reclaim a hub PID lockfile only when truly stale, preserving live Pure-Blood Hub PIDs."""
    from fractalpus.autopilot.cross_os_proc import reclaim_stale_lockfile

    inspected = inspect_hub_pid_lock(
        pid_path,
        pid_alive_fn=pid_alive_fn,
        identity_fn=identity_fn,
    )
    if inspected["active"] and inspected["pid"] is not None:
        return {
            "reclaimed": False,
            "active_pid": int(inspected["pid"]),
            "reason": "active",
            "status": "active",
            "inspection": inspected,
        }
    return reclaim_stale_lockfile(
        pid_path,
        pid_alive_fn=pid_alive_fn,
        identity_fn=identity_fn,
    )


def start_preferred_hub_daemon(
    *,
    state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
    poll_interval: float = DEFAULT_HUB_POLL_INTERVAL_SEC,
    wait_timeout: float = 0.5,
    python_hub: bool = True,
    native_bin: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Start the multi-repo hub daemon, defaulting to Python MultiRepoAutopilotHub (unstarved)."""
    eff_interval = max(0.05, float(poll_interval))
    selection = select_hub_daemon_engine(
        python_hub=python_hub,
        native_bin=native_bin,
        repo_root=repo_root,
    )
    if selection["used_native"] and selection["binary_path"]:
        from fractalpus.autopilot.heartbeat_cells.watchdog_v2 import (
            spawn_detached_autopilot,
        )
        from fractalpus.autopilot.multi_repo_hub import resolve_hub_paths

        paths = resolve_hub_paths(state_path=state_path, hub_dir=hub_dir)
        paths["dir"].mkdir(parents=True, exist_ok=True)
        pid_check = reclaim_stale_hub_pid_lock(paths["pid"])
        if pid_check.get("active_pid") is not None:
            existing_data = (pid_check.get("inspection") or {}).get("data") or {}
            return {
                "ok": True,
                "already_running": True,
                "background": True,
                "detached": True,
                "hub_mode": True,
                "hub_pid": int(pid_check["active_pid"]),
                "pid": int(pid_check["active_pid"]),
                "status": "running",
                "started_utc": str(existing_data.get("started_utc") or ""),
                "pid_path": str(paths["pid"]),
                "state_path": str(paths["state"]),
                "log_path": str(paths["log"]),
                "engine": NATIVE_DAEMON_ENGINE,
                "used_native": True,
                "binary_path": selection["binary_path"],
                "fallback_reason": None,
            }

        try:
            paths["stop"].unlink(missing_ok=True)
        except OSError:
            pass

        cmd = [
            str(selection["binary_path"]),
            "autopilot",
            "hub-run",
            "--hub-state",
            str(paths["state"]),
            "--interval",
            str(max(50, round(eff_interval * 1000.0))),
        ]
        pkg_root = Path(__file__).resolve().parents[2]
        proc, spawn_telemetry = spawn_detached_autopilot(
            cmd, cwd=pkg_root, silent_no_window=True
        )
        deadline = time.monotonic() + max(0.05, float(wait_timeout))
        winning_pid: int | None = None
        while time.monotonic() < deadline:
            check = inspect_hub_pid_lock(paths["pid"])
            if check["active"] and check["pid"] is not None:
                winning_pid = int(check["pid"])
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)

        exit_code = proc.poll()
        if winning_pid is not None or exit_code is None:
            final_pid = winning_pid if winning_pid is not None else int(proc.pid)
            return {
                "ok": True,
                "already_running": winning_pid is not None and winning_pid != int(proc.pid),
                "background": True,
                "detached": True,
                "hub_mode": True,
                "hub_pid": final_pid,
                "pid": final_pid,
                "status": "running",
                "pid_path": str(paths["pid"]),
                "state_path": str(paths["state"]),
                "log_path": str(paths["log"]),
                "engine": NATIVE_DAEMON_ENGINE,
                "used_native": True,
                "binary_path": selection["binary_path"],
                "fallback_reason": None,
                **spawn_telemetry,
            }
        # Native process exited unexpectedly; record explicit fallback reason.
        fallback_reason = f"native_exit:{exit_code}"
    else:
        fallback_reason = str(selection.get("fallback_reason") or "binary_not_found")

    from fractalpus.autopilot.multi_repo_hub import start_hub_daemon

    py_result = start_hub_daemon(
        state_path=state_path,
        hub_dir=hub_dir,
        poll_interval=eff_interval,
        wait_timeout=wait_timeout,
    )
    return {
        **py_result,
        "engine": PYTHON_FALLBACK_ENGINE,
        "used_native": False,
        "binary_path": selection.get("binary_path"),
        "fallback_reason": fallback_reason,
    }


def benchmark_daemon_resources(
    *,
    native_rss_mb: float | None = None,
    python_rss_mb: float | None = None,
    native_cpu_pct: float | None = None,
    python_cpu_pct: float | None = None,
    sample_pid: int | None = None,
) -> dict[str, Any]:
    """Compare native Blood daemon RSS/CPU against Python baseline.

    Target thresholds: ``>20x`` RAM reduction and ``<0.1%`` idle CPU.
    """
    sampled_rss_mb: float | None = None
    sampled_cpu_pct: float | None = None
    if sample_pid is not None:
        try:
            import psutil  # type: ignore[import-untyped]

            proc = psutil.Process(int(sample_pid))
            sampled_rss_mb = round(proc.memory_info().rss / (1024 * 1024), 3)
            sampled_cpu_pct = round(float(proc.cpu_percent(interval=0.0)), 3)
        except (ImportError, OSError, ValueError, RuntimeError):
            if int(sample_pid) == os.getpid():
                sampled_rss_mb = round(float(get_process_rss_mb()), 3)

    ram_ratio: float | None = None
    if (
        native_rss_mb is not None
        and python_rss_mb is not None
        and float(native_rss_mb) > 0.0
    ):
        ram_ratio = round(float(python_rss_mb) / float(native_rss_mb), 2)

    meets_ram_target = bool(ram_ratio is not None and ram_ratio >= 20.0)
    meets_cpu_target = bool(
        native_cpu_pct is not None and float(native_cpu_pct) < 0.1
    )
    honesty_status = "measured" if ram_ratio is not None else "incomplete"
    return {
        "schema_version": SCHEMA_VERSION,
        "honesty_status": honesty_status,
        "native_rss_mb": native_rss_mb,
        "python_rss_mb": python_rss_mb,
        "ram_ratio": ram_ratio,
        "meets_ram_target_20x": meets_ram_target,
        "native_cpu_pct": native_cpu_pct,
        "python_cpu_pct": python_cpu_pct,
        "meets_cpu_target_idle": meets_cpu_target,
        "sample_pid": sample_pid,
        "sampled_rss_mb": sampled_rss_mb,
        "sampled_cpu_pct": sampled_cpu_pct,
    }


def collect_machine_telemetry(
    ram_reserve_floor_mb: int = 2048,
    max_cpu_load_pct: int = 85,
) -> dict[str, int]:
    """Collect live OS RAM/CPU headroom telemetry using psutil or stdlib/Win32 fallbacks."""
    reserve_floor = max(0, int(ram_reserve_floor_mb))
    max_cpu = max(1, min(100, int(max_cpu_load_pct)))

    total_ram_mb = 0
    available_ram_mb = 0
    cpu_load_pct = 0

    try:
        import psutil  # type: ignore[import-untyped]

        vm = psutil.virtual_memory()
        total_ram_mb = int(vm.total // (1024 * 1024))
        available_ram_mb = int(vm.available // (1024 * 1024))
        cpu_load_pct = round(float(psutil.cpu_percent(interval=None)))
    except (ImportError, OSError, ValueError, RuntimeError):
        if os.name == "nt":
            try:

                class _MEMORYSTATUSEX(ctypes.Structure):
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

                mem = _MEMORYSTATUSEX()
                mem.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
                if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):  # type: ignore[attr-defined]
                    total_ram_mb = int(mem.ullTotalPhys // (1024 * 1024))
                    available_ram_mb = int(mem.ullAvailPhys // (1024 * 1024))
            except (OSError, AttributeError, ValueError, ctypes.ArgumentError):
                pass
        else:
            meminfo = Path("/proc/meminfo")
            if meminfo.is_file():
                try:
                    info: dict[str, int] = {}
                    for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                        parts = line.split()
                        if len(parts) >= 2 and parts[0].endswith(":"):
                            key = parts[0][:-1]
                            try:
                                info[key] = int(parts[1])
                            except ValueError:
                                continue
                    total_kb = info.get("MemTotal", 0)
                    avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
                    total_ram_mb = total_kb // 1024
                    available_ram_mb = avail_kb // 1024
                except OSError:
                    pass
            if hasattr(os, "getloadavg"):
                try:
                    load1 = os.getloadavg()[0]
                    cpus = max(1, os.cpu_count() or 1)
                    cpu_load_pct = round((load1 / cpus) * 100.0)
                except OSError:
                    pass

    return {
        "total_ram_mb": max(0, int(total_ram_mb)),
        "available_ram_mb": max(0, int(available_ram_mb)),
        "cpu_load_pct": max(0, min(100, int(cpu_load_pct))),
        "ram_reserve_floor_mb": reserve_floor,
        "max_cpu_load_pct": max_cpu,
    }


def _normalize_telemetry(telemetry: Mapping[str, Any] | None) -> dict[str, int]:
    if telemetry is None:
        return collect_machine_telemetry()
    return {
        "total_ram_mb": max(0, int(telemetry.get("total_ram_mb", 0))),
        "available_ram_mb": max(0, int(telemetry.get("available_ram_mb", 0))),
        "cpu_load_pct": max(0, min(100, int(telemetry.get("cpu_load_pct", 0)))),
        "ram_reserve_floor_mb": max(0, int(telemetry.get("ram_reserve_floor_mb", 2048))),
        "max_cpu_load_pct": max(1, min(100, int(telemetry.get("max_cpu_load_pct", 85)))),
    }


def _normalize_lease_request(req: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "repo_id": str(req.get("repo_id", "")),
        "requested_leases": max(0, int(req.get("requested_leases", 0))),
        "estimated_ram_per_lease_mb": max(1, int(req.get("estimated_ram_per_lease_mb", 1))),
        "priority": int(req.get("priority", 0)),
    }


def _normalize_repo_spec(repo: Mapping[str, Any]) -> dict[str, Any]:
    repo_path = str(repo.get("repo_path", ""))
    shifts_dir = repo.get("shifts_dir")
    if shifts_dir is None:
        shifts_dir = str(Path(repo_path) / ".ops" / "shifts") if repo_path else ""
    return {
        "repo_id": str(repo.get("repo_id", "")),
        "repo_path": repo_path,
        "shifts_dir": str(shifts_dir),
        "requested_leases": max(0, int(repo.get("requested_leases", 0))),
        "estimated_ram_per_lease_mb": max(1, int(repo.get("estimated_ram_per_lease_mb", 1))),
        "priority": int(repo.get("priority", 0)),
    }


def _validate_lease_decision(item: Any, index: int) -> str | None:
    if not isinstance(item, dict):
        return f"decisions[{index}]_not_object"
    if not isinstance(item.get("repo_id"), str):
        return f"decisions[{index}].repo_id_not_str"
    for int_key in ("requested_leases", "admitted_leases", "deferred_leases"):
        val = item.get(int_key)
        if not _is_strict_int(val) or val < 0:
            return f"decisions[{index}].{int_key}_invalid"
    if not isinstance(item.get("lease_reason"), str):
        return f"decisions[{index}].lease_reason_not_str"
    return None


def _validate_lease_eval_payload(data: Any) -> str | None:
    if not isinstance(data, dict):
        return "root_not_object"
    if data.get("ok") is not True:
        return "ok_not_true"
    if data.get("schema_version") != SCHEMA_VERSION:
        return "schema_version_mismatch"
    if data.get("backend") != NATIVE_BACKEND:
        return "backend_mismatch"
    for int_key in (
        "total_requested_leases",
        "total_admitted_leases",
        "total_deferred_leases",
        "remaining_usable_ram_mb",
        "native_elapsed_ms",
    ):
        val = data.get(int_key)
        if not _is_strict_int(val) or val < 0:
            return f"{int_key}_invalid"
    decisions = data.get("decisions")
    if not isinstance(decisions, list):
        return "decisions_not_list"
    for idx, item in enumerate(decisions):
        err = _validate_lease_decision(item, idx)
        if err is not None:
            return err
    return None


def _validate_hub_repo_entry(item: Any, index: int) -> str | None:
    if not isinstance(item, dict):
        return f"repos[{index}]_not_object"
    for str_key in ("repo_id", "repo_path", "status", "error", "lease_reason"):
        if not isinstance(item.get(str_key), str):
            return f"repos[{index}].{str_key}_not_str"
    for int_key in (
        "scanned_cards",
        "active_shifts",
        "protected_shifts",
        "nudged_count",
        "rescue_count",
        "corrupt_cards",
        "requested_leases",
        "admitted_leases",
        "deferred_leases",
    ):
        val = item.get(int_key)
        if not _is_strict_int(val) or val < 0:
            return f"repos[{index}].{int_key}_invalid"
    return None


def _validate_hub_tick_payload(data: Any) -> str | None:
    if not isinstance(data, dict):
        return "root_not_object"
    if data.get("ok") is not True:
        return "ok_not_true"
    if data.get("schema_version") != SCHEMA_VERSION:
        return "schema_version_mismatch"
    if data.get("backend") != NATIVE_BACKEND:
        return "backend_mismatch"
    for int_key in (
        "total_repos",
        "healthy_repos",
        "faulted_repos",
        "total_requested_leases",
        "total_admitted_leases",
        "total_deferred_leases",
        "remaining_usable_ram_mb",
        "native_elapsed_ms",
    ):
        val = data.get(int_key)
        if not _is_strict_int(val) or val < 0:
            return f"{int_key}_invalid"
    repos = data.get("repos")
    if not isinstance(repos, list):
        return "repos_not_list"
    for idx, item in enumerate(repos):
        err = _validate_hub_repo_entry(item, idx)
        if err is not None:
            return err
    return None


def _invoke_native_stdin_json(
    binary_path: Path,
    subcommand: str,
    stdin_payload: Mapping[str, Any],
    *,
    timeout_sec: float,
) -> tuple[dict[str, Any] | None, str | None]:
    encoded = json.dumps(stdin_payload, separators=(",", ":"), allow_nan=False)
    try:
        proc = subprocess.run(
            [str(binary_path), subcommand],
            input=encoded,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.1, float(timeout_sec)),
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except OSError as exc:
        return None, f"os_error:{type(exc).__name__}"

    if proc.returncode != 0:
        return None, f"nonzero_exit:{proc.returncode}"

    try:
        parsed = json.loads(proc.stdout, parse_constant=_reject_json_constant)
    except (ValueError, TypeError):
        return None, "malformed_json"

    if not isinstance(parsed, dict):
        return None, "schema_mismatch:root_not_object"
    return parsed, None


def _python_evaluate_pressure_leases(
    requests: Sequence[Mapping[str, Any]],
    telemetry: Mapping[str, int],
) -> dict[str, Any]:
    available_ram_mb = int(telemetry["available_ram_mb"])
    reserve_floor_mb = int(telemetry["ram_reserve_floor_mb"])
    cpu_load_pct = int(telemetry["cpu_load_pct"])
    max_cpu_load_pct = int(telemetry["max_cpu_load_pct"])

    usable_ram_mb = max(0, available_ram_mb - reserve_floor_mb)
    cpu_pressured = cpu_load_pct >= max_cpu_load_pct

    total_requested = 0
    total_admitted = 0
    total_deferred = 0
    decisions: list[dict[str, Any]] = []

    for req in requests:
        repo_id = str(req["repo_id"])
        requested = max(0, int(req["requested_leases"]))
        est_ram = max(1, int(req["estimated_ram_per_lease_mb"]))
        total_requested += requested

        if requested == 0:
            decisions.append(
                {
                    "repo_id": repo_id,
                    "requested_leases": 0,
                    "admitted_leases": 0,
                    "deferred_leases": 0,
                    "lease_reason": "none_requested",
                }
            )
            continue

        if cpu_pressured:
            total_deferred += requested
            decisions.append(
                {
                    "repo_id": repo_id,
                    "requested_leases": requested,
                    "admitted_leases": 0,
                    "deferred_leases": requested,
                    "lease_reason": "cpu_pressure",
                }
            )
            continue

        affordable = usable_ram_mb // est_ram
        if affordable >= requested:
            admitted = requested
            deferred = 0
            reason = "admitted"
        elif affordable > 0:
            admitted = affordable
            deferred = requested - affordable
            reason = "partial_ram_pressure"
        else:
            admitted = 0
            deferred = requested
            reason = "ram_pressure"

        usable_ram_mb -= admitted * est_ram
        total_admitted += admitted
        total_deferred += deferred
        decisions.append(
            {
                "repo_id": repo_id,
                "requested_leases": requested,
                "admitted_leases": admitted,
                "deferred_leases": deferred,
                "lease_reason": reason,
            }
        )

    return {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "backend": FALLBACK_BACKEND,
        "total_requested_leases": total_requested,
        "total_admitted_leases": total_admitted,
        "total_deferred_leases": total_deferred,
        "remaining_usable_ram_mb": usable_ram_mb,
        "native_elapsed_ms": 0,
        "decisions": decisions,
    }


def _collect_shift_card_paths(shifts_dir: Path) -> list[Path]:
    if not shifts_dir.is_dir():
        return []
    cards: list[Path] = []
    try:
        entries = sorted(shifts_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in entries:
        if entry.name == "archive":
            continue
        if entry.name == "active" and entry.is_dir():
            try:
                for sub in sorted(entry.iterdir(), key=lambda p: p.name):
                    if sub.is_file() and sub.suffix == ".json":
                        cards.append(sub)
            except OSError:
                continue
        elif entry.is_file() and entry.suffix == ".json":
            cards.append(entry)
    return cards


def _scan_shifts_dir(
    shifts_dir: Path,
    *,
    now_epoch_sec: int,
    nudge_sec: int,
    rescue_sec: int,
) -> dict[str, int]:
    scanned = 0
    active = 0
    protected = 0
    nudged = 0
    rescued = 0
    corrupt = 0

    for card_path in _collect_shift_card_paths(shifts_dir):
        scanned += 1
        try:
            data = json.loads(card_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError, TypeError):
            corrupt += 1
            continue
        if not isinstance(data, dict):
            corrupt += 1
            continue

        status = str(data.get("status") or "active").strip().lower()
        if status in _PROTECTED_SHIFT_STATUSES:
            protected += 1
            continue

        active += 1

        last_ts = data.get("last_heartbeat_epoch_sec")
        if last_ts is None:
            last_ts = data.get("last_heartbeat_epoch")
        if last_ts is None:
            last_ts = data.get("last_beat_sec")
        if isinstance(last_ts, (int, float)) and not isinstance(last_ts, bool):
            age = max(0, int(now_epoch_sec) - int(last_ts))
            if age >= int(rescue_sec):
                rescued += 1
            elif age >= int(nudge_sec):
                nudged += 1

    return {
        "scanned_cards": scanned,
        "active_shifts": active,
        "protected_shifts": protected,
        "nudged_count": nudged,
        "rescue_count": rescued,
        "corrupt_cards": corrupt,
    }


def _python_run_hub_tick(
    repos: Sequence[Mapping[str, Any]],
    telemetry: Mapping[str, int],
    *,
    now_epoch_sec: int,
    nudge_sec: int,
    rescue_sec: int,
) -> dict[str, Any]:
    available_ram_mb = int(telemetry["available_ram_mb"])
    reserve_floor_mb = int(telemetry["ram_reserve_floor_mb"])
    cpu_load_pct = int(telemetry["cpu_load_pct"])
    max_cpu_load_pct = int(telemetry["max_cpu_load_pct"])
    usable_ram_mb = max(0, available_ram_mb - reserve_floor_mb)
    cpu_pressured = cpu_load_pct >= max_cpu_load_pct

    healthy = 0
    faulted = 0
    total_requested = 0
    total_admitted = 0
    total_deferred = 0
    out_repos: list[dict[str, Any]] = []

    for repo in repos:
        repo_id = str(repo["repo_id"])
        repo_path_str = str(repo["repo_path"])
        shifts_dir = Path(str(repo["shifts_dir"]))
        requested = max(0, int(repo["requested_leases"]))
        est_ram = max(1, int(repo["estimated_ram_per_lease_mb"]))
        total_requested += requested

        if not repo_path_str or not Path(repo_path_str).is_dir():
            faulted += 1
            total_deferred += requested
            out_repos.append(
                {
                    "repo_id": repo_id,
                    "repo_path": repo_path_str,
                    "status": "error",
                    "error": "repo_path_missing",
                    "scanned_cards": 0,
                    "active_shifts": 0,
                    "protected_shifts": 0,
                    "nudged_count": 0,
                    "rescue_count": 0,
                    "corrupt_cards": 0,
                    "requested_leases": requested,
                    "admitted_leases": 0,
                    "deferred_leases": requested,
                    "lease_reason": "repo_faulted",
                }
            )
            continue

        healthy += 1
        scan = _scan_shifts_dir(
            shifts_dir,
            now_epoch_sec=now_epoch_sec,
            nudge_sec=nudge_sec,
            rescue_sec=rescue_sec,
        )

        if requested == 0:
            admitted = 0
            deferred = 0
            reason = "none_requested"
        elif cpu_pressured:
            admitted = 0
            deferred = requested
            reason = "cpu_pressure"
        else:
            affordable = usable_ram_mb // est_ram
            if affordable >= requested:
                admitted = requested
                deferred = 0
                reason = "admitted"
            elif affordable > 0:
                admitted = affordable
                deferred = requested - affordable
                reason = "partial_ram_pressure"
            else:
                admitted = 0
                deferred = requested
                reason = "ram_pressure"
            usable_ram_mb -= admitted * est_ram

        total_admitted += admitted
        total_deferred += deferred
        out_repos.append(
            {
                "repo_id": repo_id,
                "repo_path": repo_path_str,
                "status": "ok",
                "error": "",
                **scan,
                "requested_leases": requested,
                "admitted_leases": admitted,
                "deferred_leases": deferred,
                "lease_reason": reason,
            }
        )

    return {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "backend": FALLBACK_BACKEND,
        "total_repos": len(out_repos),
        "healthy_repos": healthy,
        "faulted_repos": faulted,
        "total_requested_leases": total_requested,
        "total_admitted_leases": total_admitted,
        "total_deferred_leases": total_deferred,
        "remaining_usable_ram_mb": usable_ram_mb,
        "native_elapsed_ms": 0,
        "repos": out_repos,
    }


def evaluate_pressure_leases(
    requests: Sequence[Mapping[str, Any]],
    *,
    telemetry: Mapping[str, Any] | None = None,
    native_bin: str | Path | None = None,
    repo_root: str | Path | None = None,
    timeout_sec: float = 5.0,
    disable_native: bool = False,
) -> dict[str, Any]:
    """Evaluate dynamic OS RAM/CPU pressure leases via native Blood or Python fallback."""
    t0 = time.perf_counter()
    norm_telemetry = _normalize_telemetry(telemetry)
    norm_requests = [_normalize_lease_request(r) for r in requests]
    stdin_payload = {
        "schema_version": SCHEMA_VERSION,
        "telemetry": norm_telemetry,
        "requests": norm_requests,
    }

    resolved: Path | None = None
    binary_sha256: str | None = None
    fallback_reason: str | None = None

    if disable_native:
        fallback_reason = "disable_native"
    else:
        resolved = resolve_autopilot_hub_bin(native_bin=native_bin, repo_root=repo_root)
        if resolved is None:
            fallback_reason = "binary_not_found"
        else:
            binary_sha256 = _file_sha256(resolved)
            payload, err = _invoke_native_stdin_json(
                resolved,
                "lease-eval",
                stdin_payload,
                timeout_sec=timeout_sec,
            )
            if err is not None:
                fallback_reason = err
            else:
                schema_err = _validate_lease_eval_payload(payload)
                if schema_err is not None:
                    fallback_reason = f"schema_mismatch:{schema_err}"
                else:
                    assert payload is not None
                    result = dict(payload)
                    result["used_native"] = True
                    result["fallback_reason"] = None
                    result["binary_path"] = str(resolved)
                    result["binary_sha256"] = binary_sha256
                    result["process_rss_mb"] = get_process_rss_mb()
                    result["bridge_elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
                    return result

    fallback = _python_evaluate_pressure_leases(norm_requests, norm_telemetry)
    fallback["used_native"] = False
    fallback["fallback_reason"] = fallback_reason
    fallback["binary_path"] = str(resolved) if resolved is not None else None
    fallback["binary_sha256"] = binary_sha256
    fallback["process_rss_mb"] = get_process_rss_mb()
    fallback["bridge_elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
    return fallback


def run_hub_tick(
    repos: Sequence[Mapping[str, Any]],
    *,
    telemetry: Mapping[str, Any] | None = None,
    now_epoch_sec: int | None = None,
    nudge_sec: int = 120,
    rescue_sec: int = 240,
    native_bin: str | Path | None = None,
    repo_root: str | Path | None = None,
    timeout_sec: float = 5.0,
    disable_native: bool = False,
) -> dict[str, Any]:
    """Run a unified multi-repo autopilot hub tick via native Blood or Python fallback."""
    t0 = time.perf_counter()
    norm_telemetry = _normalize_telemetry(telemetry)
    norm_repos = [_normalize_repo_spec(r) for r in repos]
    eff_now = int(now_epoch_sec) if now_epoch_sec is not None else int(time.time())
    stdin_payload = {
        "schema_version": SCHEMA_VERSION,
        "now_epoch_sec": eff_now,
        "nudge_sec": max(0, int(nudge_sec)),
        "rescue_sec": max(0, int(rescue_sec)),
        "telemetry": norm_telemetry,
        "repos": norm_repos,
    }

    resolved: Path | None = None
    binary_sha256: str | None = None
    fallback_reason: str | None = None

    if disable_native:
        fallback_reason = "disable_native"
    else:
        resolved = resolve_autopilot_hub_bin(native_bin=native_bin, repo_root=repo_root)
        if resolved is None:
            fallback_reason = "binary_not_found"
        else:
            binary_sha256 = _file_sha256(resolved)
            payload, err = _invoke_native_stdin_json(
                resolved,
                "hub-tick",
                stdin_payload,
                timeout_sec=timeout_sec,
            )
            if err is not None:
                fallback_reason = err
            else:
                schema_err = _validate_hub_tick_payload(payload)
                if schema_err is not None:
                    fallback_reason = f"schema_mismatch:{schema_err}"
                else:
                    assert payload is not None
                    result = dict(payload)
                    result["used_native"] = True
                    result["fallback_reason"] = None
                    result["binary_path"] = str(resolved)
                    result["binary_sha256"] = binary_sha256
                    result["process_rss_mb"] = get_process_rss_mb()
                    result["bridge_elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
                    return result

    fallback = _python_run_hub_tick(
        norm_repos,
        norm_telemetry,
        now_epoch_sec=eff_now,
        nudge_sec=max(0, int(nudge_sec)),
        rescue_sec=max(0, int(rescue_sec)),
    )
    fallback["used_native"] = False
    fallback["fallback_reason"] = fallback_reason
    fallback["binary_path"] = str(resolved) if resolved is not None else None
    fallback["binary_sha256"] = binary_sha256
    fallback["process_rss_mb"] = get_process_rss_mb()
    fallback["bridge_elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
    return fallback


__all__ = [
    "DEFAULT_HUB_POLL_INTERVAL_SEC",
    "ENV_HUB_BIN",
    "ENV_NATIVE_DAEMON_BIN",
    "ENV_PYTHON_HUB",
    "FALLBACK_BACKEND",
    "NATIVE_BACKEND",
    "NATIVE_DAEMON_ENGINE",
    "PYTHON_FALLBACK_ENGINE",
    "SCHEMA_VERSION",
    "benchmark_daemon_resources",
    "collect_machine_telemetry",
    "evaluate_pressure_leases",
    "inspect_hub_pid_lock",
    "is_python_hub_opt_out",
    "probe_native_hub_run_support",
    "reclaim_stale_hub_pid_lock",
    "resolve_autopilot_hub_bin",
    "resolve_native_daemon_bin",
    "run_hub_tick",
    "select_hub_daemon_engine",
    "start_preferred_hub_daemon",
]
