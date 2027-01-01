"""Dynamic host real-computer runtime capability probe.

Zero hardcoded machine paths or usernames. All host discovery uses
``shutil.which``, ``os.environ``, ``Path.home()``, ``platform``, and
optional injectable probe functions for deterministic unit testing.

Canon Law 1: WGC/UIA perception is strictly read-only; all mutations
require genuine OS hardware input.
"""

from __future__ import annotations

import ctypes
import os
import platform
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Default resource footprints used purely for dynamic headroom division
# (NOT invented concurrency caps — there is no upper ceiling clamping).
DEFAULT_ESTIMATED_RAM_MB_PER_PROFILE: int = 512
DEFAULT_ESTIMATED_DISK_MB_PER_PROFILE: int = 256

# Standard real-computer studio tools to probe via PATH.
STUDIO_TOOL_CANDIDATES: dict[str, tuple[str, ...]] = {
    "chrome": ("chrome", "google-chrome", "chromium", "chromium-browser", "msedge"),
    "blender": ("blender",),
    "reaper": ("reaper",),
    "ffmpeg": ("ffmpeg",),
    "git": ("git",),
    "python": ("python", "python3"),
}

_WINDOWS_CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


@dataclass(frozen=True)
class ToolProbeResult:
    """Discovery receipt for a single host studio tool."""

    tool_id: str
    available: bool
    resolved_command: str | None
    resolved_path: str | None
    provenance: str  # "probed_live" | "probed_unavailable"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_id": self.tool_id,
            "available": self.available,
            "resolved_command": self.resolved_command,
            "resolved_path": self.resolved_path,
            "provenance": self.provenance,
        }


@dataclass(frozen=True)
class ChromeProfileCapacity:
    """Dynamic Chrome profile capacity derived from live RAM/disk headroom.

    No invented hard caps are applied; capacity scales linearly with live
    available resources and reports ``None`` when a metric cannot be probed.
    """

    available_ram_mb: int | None
    available_disk_mb: int | None
    ram_mb_per_profile: int
    disk_mb_per_profile: int
    estimated_profiles_by_ram: int | None
    estimated_profiles_by_disk: int | None
    estimated_profile_capacity: int | None
    limiting_resource: str | None
    provenance: str  # "probed_live" | "probed_partial" | "probed_unavailable"

    def to_dict(self) -> dict[str, Any]:
        return {
            "available_ram_mb": self.available_ram_mb,
            "available_disk_mb": self.available_disk_mb,
            "ram_mb_per_profile": self.ram_mb_per_profile,
            "disk_mb_per_profile": self.disk_mb_per_profile,
            "estimated_profiles_by_ram": self.estimated_profiles_by_ram,
            "estimated_profiles_by_disk": self.estimated_profiles_by_disk,
            "estimated_profile_capacity": self.estimated_profile_capacity,
            "limiting_resource": self.limiting_resource,
            "provenance": self.provenance,
        }


@dataclass(frozen=True)
class PerceptionReadiness:
    """Read-only WGC/UIA perception readiness (strict Canon Law 1)."""

    wgc_available: bool
    uia_available: bool
    perception_mode: str = "read_only"
    mutation_mode: str = "hardware_input_required"
    provenance: str = "probed_live"
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "wgc_available": self.wgc_available,
            "uia_available": self.uia_available,
            "perception_mode": self.perception_mode,
            "mutation_mode": self.mutation_mode,
            "provenance": self.provenance,
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class BloodBinaryHealth:
    """Availability and version receipt for the ``blood`` compiler binary."""

    available: bool
    resolved_path: str | None
    version: str | None
    provenance: str  # "probed_live" | "probed_unavailable"
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "resolved_path": self.resolved_path,
            "version": self.version,
            "provenance": self.provenance,
            "error": self.error,
        }


@dataclass(frozen=True)
class RuntimeCapabilityReport:
    """Complete JSON-serializable dynamic host runtime capability report."""

    platform_system: str
    platform_release: str
    python_version: str
    elapsed_ms: float
    tools: dict[str, ToolProbeResult] = field(default_factory=dict)
    chrome_profile_capacity: ChromeProfileCapacity | None = None
    perception_readiness: PerceptionReadiness | None = None
    blood_health: BloodBinaryHealth | None = None
    honesty_level: str = "probed_live"

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": {
                "system": self.platform_system,
                "release": self.platform_release,
                "python_version": self.python_version,
            },
            "elapsed_ms": round(self.elapsed_ms, 2),
            "honesty_level": self.honesty_level,
            "tools": {k: v.to_dict() for k, v in self.tools.items()},
            "chrome_profile_capacity": (
                self.chrome_profile_capacity.to_dict()
                if self.chrome_profile_capacity is not None
                else None
            ),
            "perception_readiness": (
                self.perception_readiness.to_dict()
                if self.perception_readiness is not None
                else None
            ),
            "blood_health": (
                self.blood_health.to_dict() if self.blood_health is not None else None
            ),
        }


def _default_available_ram_bytes() -> int | None:
    """Probe live available physical RAM in bytes without third-party deps."""
    if sys.platform == "win32":
        try:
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

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return int(stat.ullAvailPhys)
        except (AttributeError, OSError, ValueError):
            return None
        return None

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
        except (OSError, ValueError):
            return None
    return None


def _default_available_disk_bytes(target_dir: Path | None = None) -> int | None:
    """Probe live free disk space in bytes at ``target_dir`` (default: ``Path.home()``)."""
    path = target_dir if target_dir is not None else Path.home()
    try:
        return int(shutil.disk_usage(path).free)
    except OSError:
        return None


def _default_wgc_uia_probe(platform_name: str) -> tuple[bool, bool, tuple[str, ...]]:
    """Lightweight read-only probe for WGC/UIA availability (Canon Law 1)."""
    if platform_name.lower() != "windows":
        return (False, False, ("wgc_uia_windows_only",))

    notes: list[str] = []
    wgc_ok = False
    uia_ok = False
    try:
        wgc_ok = hasattr(ctypes, "windll") and hasattr(ctypes.windll, "d3d11")
    except (AttributeError, OSError):
        notes.append("wgc_d3d11_unavailable")
    try:
        uia_ok = hasattr(ctypes, "windll") and hasattr(ctypes.windll, "ole32")
    except (AttributeError, OSError):
        notes.append("uia_ole32_unavailable")
    return (wgc_ok, uia_ok, tuple(notes))


def _subprocess_creationflags() -> int:
    return _WINDOWS_CREATE_NO_WINDOW if sys.platform == "win32" else 0


def _default_blood_version_runner(binary_path: str) -> tuple[int, str, str]:
    """Run ``blood --version`` with ``CREATE_NO_WINDOW`` on Windows."""
    try:
        proc = subprocess.run(
            [binary_path, "--version"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
            creationflags=_subprocess_creationflags(),
        )
        return (proc.returncode, proc.stdout.strip(), proc.stderr.strip())
    except (OSError, subprocess.SubprocessError) as exc:
        return (-1, "", str(exc))


def probe_studio_tools(
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    candidates: Mapping[str, tuple[str, ...]] = STUDIO_TOOL_CANDIDATES,
) -> dict[str, ToolProbeResult]:
    """Probe availability of real-computer studio tools via ``which_fn``."""
    results: dict[str, ToolProbeResult] = {}
    for tool_id, names in candidates.items():
        found_cmd: str | None = None
        found_path: str | None = None
        for cmd in names:
            resolved = which_fn(cmd)
            if resolved:
                found_cmd = cmd
                found_path = resolved
                break
        results[tool_id] = ToolProbeResult(
            tool_id=tool_id,
            available=found_path is not None,
            resolved_command=found_cmd,
            resolved_path=found_path,
            provenance="probed_live" if found_path is not None else "probed_unavailable",
        )
    return results


def estimate_chrome_profile_capacity(
    *,
    available_ram_bytes: int | None,
    available_disk_bytes: int | None,
    ram_mb_per_profile: int = DEFAULT_ESTIMATED_RAM_MB_PER_PROFILE,
    disk_mb_per_profile: int = DEFAULT_ESTIMATED_DISK_MB_PER_PROFILE,
) -> ChromeProfileCapacity:
    """Compute dynamic Chrome profile capacity purely from live RAM/disk headroom."""
    safe_ram_unit = max(1, ram_mb_per_profile)
    safe_disk_unit = max(1, disk_mb_per_profile)

    ram_mb = (
        max(0, available_ram_bytes // (1024 * 1024))
        if available_ram_bytes is not None
        else None
    )
    disk_mb = (
        max(0, available_disk_bytes // (1024 * 1024))
        if available_disk_bytes is not None
        else None
    )

    by_ram = ram_mb // safe_ram_unit if ram_mb is not None else None
    by_disk = disk_mb // safe_disk_unit if disk_mb is not None else None

    if by_ram is not None and by_disk is not None:
        if by_ram <= by_disk:
            capacity, limiter = by_ram, "ram"
        else:
            capacity, limiter = by_disk, "disk"
        provenance = "probed_live"
    elif by_ram is not None:
        capacity, limiter, provenance = by_ram, "ram", "probed_partial"
    elif by_disk is not None:
        capacity, limiter, provenance = by_disk, "disk", "probed_partial"
    else:
        capacity, limiter, provenance = None, None, "probed_unavailable"

    return ChromeProfileCapacity(
        available_ram_mb=ram_mb,
        available_disk_mb=disk_mb,
        ram_mb_per_profile=safe_ram_unit,
        disk_mb_per_profile=safe_disk_unit,
        estimated_profiles_by_ram=by_ram,
        estimated_profiles_by_disk=by_disk,
        estimated_profile_capacity=capacity,
        limiting_resource=limiter,
        provenance=provenance,
    )


def _blood_candidate_paths(
    env: Mapping[str, str],
    home_dir: Path,
) -> list[Path]:
    """Return dynamic env/home-relative candidate paths for the ``blood`` binary."""
    candidates: list[Path] = []
    env_bin = env.get("BLOOD_BIN")
    if env_bin:
        candidates.append(Path(env_bin))
    exe_names = ("blood.exe", "blood") if sys.platform == "win32" else ("blood",)
    for rel in ((".local", "bin"), (".cargo", "bin")):
        base = home_dir.joinpath(*rel)
        for exe in exe_names:
            candidates.append(base / exe)
    return candidates


def probe_blood_health(
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    env: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
    version_runner: Callable[[str], tuple[int, str, str]] = _default_blood_version_runner,
    run_version: bool = True,
) -> BloodBinaryHealth:
    """Discover ``blood`` dynamically and optionally capture ``--version`` receipt."""
    active_env = os.environ if env is None else env
    active_home = Path.home() if home_dir is None else home_dir

    resolved = which_fn("blood")
    if not resolved:
        for candidate in _blood_candidate_paths(active_env, active_home):
            if candidate.is_file():
                resolved = str(candidate)
                break

    if not resolved:
        return BloodBinaryHealth(
            available=False,
            resolved_path=None,
            version=None,
            provenance="probed_unavailable",
            error="blood binary not found on PATH or standard user locations",
        )

    if not run_version:
        return BloodBinaryHealth(
            available=True,
            resolved_path=resolved,
            version=None,
            provenance="probed_live",
        )

    rc, stdout, stderr = version_runner(resolved)
    if rc == 0:
        first_line = stdout.splitlines()[0].strip() if stdout else ""
        return BloodBinaryHealth(
            available=True,
            resolved_path=resolved,
            version=first_line or None,
            provenance="probed_live",
        )

    return BloodBinaryHealth(
        available=False,
        resolved_path=resolved,
        version=None,
        provenance="probed_unavailable",
        error=stderr or f"blood --version exited with code {rc}",
    )


def probe_runtime_capabilities(
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    available_ram_bytes_fn: Callable[[], int | None] = _default_available_ram_bytes,
    available_disk_bytes_fn: Callable[[Path | None], int | None] = _default_available_disk_bytes,
    wgc_uia_probe_fn: Callable[[str], tuple[bool, bool, tuple[str, ...]]] = _default_wgc_uia_probe,
    blood_version_runner: Callable[[str], tuple[int, str, str]] = _default_blood_version_runner,
    env: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
    run_blood_version: bool = True,
    ram_mb_per_profile: int = DEFAULT_ESTIMATED_RAM_MB_PER_PROFILE,
    disk_mb_per_profile: int = DEFAULT_ESTIMATED_DISK_MB_PER_PROFILE,
) -> RuntimeCapabilityReport:
    """Run all dynamic host real-computer runtime probes and return a receipt report."""
    t0 = time.perf_counter()
    sys_name = platform.system()
    sys_release = platform.release()
    py_ver = platform.python_version()

    tools = probe_studio_tools(which_fn=which_fn)
    ram_bytes = available_ram_bytes_fn()
    disk_bytes = available_disk_bytes_fn(home_dir)
    capacity = estimate_chrome_profile_capacity(
        available_ram_bytes=ram_bytes,
        available_disk_bytes=disk_bytes,
        ram_mb_per_profile=ram_mb_per_profile,
        disk_mb_per_profile=disk_mb_per_profile,
    )
    wgc_ok, uia_ok, perception_notes = wgc_uia_probe_fn(sys_name)
    perception = PerceptionReadiness(
        wgc_available=wgc_ok,
        uia_available=uia_ok,
        perception_mode="read_only",
        mutation_mode="hardware_input_required",
        provenance="probed_live",
        notes=perception_notes,
    )
    blood_health = probe_blood_health(
        which_fn=which_fn,
        env=env,
        home_dir=home_dir,
        version_runner=blood_version_runner,
        run_version=run_blood_version,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return RuntimeCapabilityReport(
        platform_system=sys_name,
        platform_release=sys_release,
        python_version=py_ver,
        elapsed_ms=elapsed_ms,
        tools=tools,
        chrome_profile_capacity=capacity,
        perception_readiness=perception,
        blood_health=blood_health,
        honesty_level="probed_live",
    )
