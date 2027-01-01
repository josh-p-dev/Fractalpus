"""Cross-OS Resource-Adaptive Concurrency Governor (EY-3).

Computes safe, unbounded parallelism strictly from live hardware telemetry
(RAM, CPU, disk) and provider backpressure signals (active 429 cooldown and
``Retry-After`` windows). Uses only the Python 3.10+ standard library and
enforces zero artificial static worker ceilings.
"""

from __future__ import annotations

import ctypes
import math
import os
import platform
import shutil
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .multi_provider_backpressure_crucible import (
    DEFAULT_PROVIDERS,
    MultiProviderCrucibleReceipt,
    PressureWindow,
    ProviderBurstWindow,
    ProviderCrucibleMetrics,
    ProviderSpec,
    run_multi_provider_backpressure_crucible,
)
from .worktree_volume_balancer import (
    VolumeBalancePlan,
    VolumeSnapshot,
    WorktreeEntry,
    plan_disk_floor_reclaim,
    select_target_volume,
)

_MIB = 1024.0 * 1024.0
_DEFAULT_PER_WORKER_RAM_MB = 512.0
_DEFAULT_PER_WORKER_DISK_MB = 256.0
_DEFAULT_MIN_RAM_RESERVE_PCT = 10.0
_DEFAULT_CRITICAL_RAM_USED_PCT = 90.0
_DEFAULT_CRITICAL_DISK_MB = 256.0
_DEFAULT_CPU_SCALE_FACTOR = 4.0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ResourceTelemetry:
    """Snapshot of host hardware headroom and active provider backpressure."""

    free_ram_mb: float
    total_ram_mb: float
    cpu_util_pct: float
    cpu_count: int
    free_disk_mb: float
    active_429_cooldown_s: float = 0.0
    retry_after_s: float = 0.0
    per_worker_ram_mb: float = _DEFAULT_PER_WORKER_RAM_MB
    per_worker_disk_mb: float = _DEFAULT_PER_WORKER_DISK_MB
    sampled_utc: str = ""

    @property
    def ram_used_pct(self) -> float:
        """Percentage of total RAM currently in use (0.0..100.0)."""
        if self.total_ram_mb <= 0.0 or not math.isfinite(self.total_ram_mb):
            return 0.0
        free = max(0.0, self.free_ram_mb)
        used = max(0.0, self.total_ram_mb - free)
        return min(100.0, (used / self.total_ram_mb) * 100.0)


def _sample_windows_memory_and_cpu() -> tuple[float, float, float]:
    """Sample (free_ram_mb, total_ram_mb, cpu_util_pct) on Windows via ctypes."""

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
            ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    kernel32 = getattr(ctypes, "windll", None)
    if kernel32 is not None:
        ok = kernel32.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        if ok:
            total_mb = float(status.ullTotalPhys) / _MIB
            free_mb = float(status.ullAvailPhys) / _MIB
            # Windows has no os.getloadavg(); approximate pressure via dwMemoryLoad only if needed.
            return free_mb, total_mb, 0.0
    return 0.0, 0.0, 0.0


def _sample_linux_memory_and_cpu(cpu_count: int) -> tuple[float, float, float]:
    """Sample (free_ram_mb, total_ram_mb, cpu_util_pct) on Linux."""
    total_mb = 0.0
    free_mb = 0.0
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        try:
            values_kb: dict[str, float] = {}
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if ":" not in line:
                    continue
                key, rest = line.split(":", 1)
                parts = rest.strip().split()
                if parts:
                    try:
                        values_kb[key.strip()] = float(parts[0])
                    except ValueError:
                        continue
            total_mb = values_kb.get("MemTotal", 0.0) / 1024.0
            if "MemAvailable" in values_kb:
                free_mb = values_kb["MemAvailable"] / 1024.0
            else:
                free_mb = (
                    values_kb.get("MemFree", 0.0)
                    + values_kb.get("Buffers", 0.0)
                    + values_kb.get("Cached", 0.0)
                ) / 1024.0
        except OSError:
            pass

    cpu_util_pct = 0.0
    try:
        load_1m, _, _ = os.getloadavg()
        denom = max(1, cpu_count)
        cpu_util_pct = min(100.0, max(0.0, (load_1m / denom) * 100.0))
    except (AttributeError, OSError):
        pass
    return free_mb, total_mb, cpu_util_pct


def _sample_macos_memory_and_cpu(cpu_count: int) -> tuple[float, float, float]:
    """Sample (free_ram_mb, total_ram_mb, cpu_util_pct) on macOS via sysctl/vm_stat."""
    total_mb = 0.0
    free_mb = 0.0
    try:
        raw_total = subprocess.check_output(
            ["sysctl", "-n", "hw.memsize"],
            text=True,
            timeout=2.0,
        ).strip()
        total_mb = float(raw_total) / _MIB
    except (OSError, ValueError, subprocess.SubprocessError):
        pass

    try:
        vm_out = subprocess.check_output(
            ["vm_stat"],
            text=True,
            timeout=2.0,
        )
        page_size = 4096.0
        free_pages = 0.0
        for line in vm_out.splitlines():
            lower = line.lower()
            if "page size of" in lower:
                tokens = lower.split()
                for tok in tokens:
                    if tok.isdigit():
                        page_size = float(tok)
                        break
            elif lower.startswith(("pages free:", "pages inactive:", "pages speculative:")):
                rhs = line.split(":", 1)[1].strip().rstrip(".")
                try:
                    free_pages += float(rhs)
                except ValueError:
                    continue
        if free_pages > 0.0:
            free_mb = (free_pages * page_size) / _MIB
    except (OSError, ValueError, subprocess.SubprocessError):
        pass

    cpu_util_pct = 0.0
    try:
        load_1m, _, _ = os.getloadavg()
        denom = max(1, cpu_count)
        cpu_util_pct = min(100.0, max(0.0, (load_1m / denom) * 100.0))
    except (AttributeError, OSError):
        pass
    return free_mb, total_mb, cpu_util_pct


def sample_resource_telemetry(
    *,
    disk_path: str | Path = ".",
    active_429_cooldown_s: float = 0.0,
    retry_after_s: float = 0.0,
    per_worker_ram_mb: float = _DEFAULT_PER_WORKER_RAM_MB,
    per_worker_disk_mb: float = _DEFAULT_PER_WORKER_DISK_MB,
) -> ResourceTelemetry:
    """Sample live cross-OS RAM, CPU, and disk headroom using stdlib only."""
    cpu_count = max(1, os.cpu_count() or 1)
    system = platform.system().lower()

    if system == "windows":
        free_ram_mb, total_ram_mb, cpu_util_pct = _sample_windows_memory_and_cpu()
    elif system == "darwin":
        free_ram_mb, total_ram_mb, cpu_util_pct = _sample_macos_memory_and_cpu(cpu_count)
    else:
        free_ram_mb, total_ram_mb, cpu_util_pct = _sample_linux_memory_and_cpu(cpu_count)

    free_disk_mb = 0.0
    try:
        usage = shutil.disk_usage(str(disk_path))
        free_disk_mb = float(usage.free) / _MIB
    except OSError:
        pass

    return ResourceTelemetry(
        free_ram_mb=max(0.0, free_ram_mb),
        total_ram_mb=max(0.0, total_ram_mb),
        cpu_util_pct=min(100.0, max(0.0, cpu_util_pct)),
        cpu_count=cpu_count,
        free_disk_mb=max(0.0, free_disk_mb),
        active_429_cooldown_s=max(0.0, float(active_429_cooldown_s)),
        retry_after_s=max(0.0, float(retry_after_s)),
        per_worker_ram_mb=max(1.0, float(per_worker_ram_mb)),
        per_worker_disk_mb=max(1.0, float(per_worker_disk_mb)),
        sampled_utc=_utc_now_iso(),
    )


def recommended_parallelism(
    telemetry: ResourceTelemetry,
    *,
    per_worker_ram_mb: float | None = None,
    per_worker_disk_mb: float | None = None,
    min_ram_reserve_pct: float = _DEFAULT_MIN_RAM_RESERVE_PCT,
    critical_ram_used_pct: float = _DEFAULT_CRITICAL_RAM_USED_PCT,
    critical_disk_mb: float = _DEFAULT_CRITICAL_DISK_MB,
    cpu_scale_factor: float = _DEFAULT_CPU_SCALE_FACTOR,
) -> int:
    """Compute real-time safe parallelism from hardware headroom and backpressure.

    No artificial static worker ceiling is applied: high-headroom machines scale
    linearly with available RAM, disk, and CPU capacity.
    """
    if telemetry.active_429_cooldown_s > 0.0 or telemetry.retry_after_s > 0.0:
        return 0

    free_disk_mb = max(0.0, float(telemetry.free_disk_mb))
    if free_disk_mb <= critical_disk_mb:
        return 0 if free_disk_mb <= (critical_disk_mb * 0.25) else 1

    worker_ram = max(
        1.0,
        float(
            telemetry.per_worker_ram_mb
            if per_worker_ram_mb is None
            else per_worker_ram_mb
        ),
    )
    worker_disk = max(
        1.0,
        float(
            telemetry.per_worker_disk_mb
            if per_worker_disk_mb is None
            else per_worker_disk_mb
        ),
    )

    total_ram = max(0.0, float(telemetry.total_ram_mb))
    free_ram = max(0.0, float(telemetry.free_ram_mb))
    used_pct = telemetry.ram_used_pct

    if total_ram > 0.0 and used_pct >= critical_ram_used_pct:
        return 1

    reserve_mb = total_ram * (max(0.0, min(50.0, min_ram_reserve_pct)) / 100.0)
    usable_ram_mb = max(0.0, free_ram - reserve_mb)
    ram_budget = int(usable_ram_mb // worker_ram)
    if ram_budget < 1:
        return 1

    usable_disk_mb = max(0.0, free_disk_mb - critical_disk_mb)
    disk_budget = int(usable_disk_mb // worker_disk)
    if disk_budget < 1:
        return 1

    cpu_count = max(1, int(telemetry.cpu_count))
    cpu_util = min(100.0, max(0.0, float(telemetry.cpu_util_pct)))
    headroom_ratio = max(0.05, (100.0 - cpu_util) / 100.0)
    cpu_budget = max(1, math.floor(cpu_count * cpu_scale_factor * headroom_ratio))

    return max(1, min(ram_budget, disk_budget, cpu_budget))


class AdaptiveConcurrencyGovernor:
    """Stateful helper that derives unbounded concurrency from live telemetry."""

    def __init__(
        self,
        *,
        sampler: Callable[..., ResourceTelemetry] = sample_resource_telemetry,
        per_worker_ram_mb: float = _DEFAULT_PER_WORKER_RAM_MB,
        per_worker_disk_mb: float = _DEFAULT_PER_WORKER_DISK_MB,
        min_ram_reserve_pct: float = _DEFAULT_MIN_RAM_RESERVE_PCT,
        critical_ram_used_pct: float = _DEFAULT_CRITICAL_RAM_USED_PCT,
        critical_disk_mb: float = _DEFAULT_CRITICAL_DISK_MB,
        cpu_scale_factor: float = _DEFAULT_CPU_SCALE_FACTOR,
    ) -> None:
        self._sampler = sampler
        self._per_worker_ram_mb = max(1.0, float(per_worker_ram_mb))
        self._per_worker_disk_mb = max(1.0, float(per_worker_disk_mb))
        self._min_ram_reserve_pct = float(min_ram_reserve_pct)
        self._critical_ram_used_pct = float(critical_ram_used_pct)
        self._critical_disk_mb = float(critical_disk_mb)
        self._cpu_scale_factor = float(cpu_scale_factor)
        self._provider_cooldown_until: dict[str, float] = {}

    def record_provider_429(
        self,
        provider: str,
        *,
        retry_after_s: float,
        now_s: float | None = None,
    ) -> float:
        """Record an isolated ``429``/``Retry-After`` cooldown window for ``provider``."""
        key = provider.strip().lower()
        if not key:
            raise ValueError("provider name must be non-empty")
        now = time.monotonic() if now_s is None else float(now_s)
        duration = max(0.0, float(retry_after_s))
        until = max(self._provider_cooldown_until.get(key, now), now + duration)
        self._provider_cooldown_until[key] = until
        return max(0.0, until - now)

    def provider_cooldown_remaining(
        self,
        provider: str,
        *,
        now_s: float | None = None,
    ) -> float:
        """Return remaining cooldown seconds for ``provider`` (0.0 when healthy)."""
        key = provider.strip().lower()
        until = self._provider_cooldown_until.get(key)
        if until is None:
            return 0.0
        now = time.monotonic() if now_s is None else float(now_s)
        remaining = until - now
        if remaining <= 0.0:
            self._provider_cooldown_until.pop(key, None)
            return 0.0
        return remaining

    def recommend_for_provider(
        self,
        provider: str,
        telemetry: ResourceTelemetry | None = None,
        *,
        now_s: float | None = None,
        active_429_cooldown_s: float = 0.0,
        retry_after_s: float = 0.0,
    ) -> int:
        """Return safe parallelism for ``provider`` with isolated cooldown tracking."""
        cooldown = max(
            self.provider_cooldown_remaining(provider, now_s=now_s),
            max(0.0, float(active_429_cooldown_s)),
        )
        return self.recommend(
            telemetry,
            active_429_cooldown_s=cooldown,
            retry_after_s=retry_after_s,
        )

    def run_backpressure_crucible(
        self,
        *,
        providers: Sequence[ProviderSpec] | None = None,
        pressure_windows: Sequence[PressureWindow] | None = None,
        total_ticks: int = 24,
        tick_duration_s: float = 1.0,
    ) -> MultiProviderCrucibleReceipt:
        """Execute the deterministic multi-provider 429 & OS-headroom crucible."""
        return run_multi_provider_backpressure_crucible(
            providers=providers,
            pressure_windows=pressure_windows,
            total_ticks=total_ticks,
            tick_duration_s=tick_duration_s,
            governor=self,
        )

    def recommend(
        self,
        telemetry: ResourceTelemetry | None = None,
        *,
        active_429_cooldown_s: float = 0.0,
        retry_after_s: float = 0.0,
    ) -> int:
        """Return safe parallelism for the provided or freshly sampled telemetry."""
        sample = (
            telemetry
            if telemetry is not None
            else self._sampler(
                active_429_cooldown_s=active_429_cooldown_s,
                retry_after_s=retry_after_s,
                per_worker_ram_mb=self._per_worker_ram_mb,
                per_worker_disk_mb=self._per_worker_disk_mb,
            )
        )
        if telemetry is not None and (active_429_cooldown_s > 0.0 or retry_after_s > 0.0):
            sample = ResourceTelemetry(
                free_ram_mb=sample.free_ram_mb,
                total_ram_mb=sample.total_ram_mb,
                cpu_util_pct=sample.cpu_util_pct,
                cpu_count=sample.cpu_count,
                free_disk_mb=sample.free_disk_mb,
                active_429_cooldown_s=max(sample.active_429_cooldown_s, float(active_429_cooldown_s)),
                retry_after_s=max(sample.retry_after_s, float(retry_after_s)),
                per_worker_ram_mb=sample.per_worker_ram_mb,
                per_worker_disk_mb=sample.per_worker_disk_mb,
                sampled_utc=sample.sampled_utc,
            )
        return recommended_parallelism(
            sample,
            per_worker_ram_mb=self._per_worker_ram_mb,
            per_worker_disk_mb=self._per_worker_disk_mb,
            min_ram_reserve_pct=self._min_ram_reserve_pct,
            critical_ram_used_pct=self._critical_ram_used_pct,
            critical_disk_mb=self._critical_disk_mb,
            cpu_scale_factor=self._cpu_scale_factor,
        )

    def plan_volume_balance(
        self,
        worktrees: Sequence[WorktreeEntry],
        volumes: Sequence[VolumeSnapshot],
        *,
        disk_floor_mb: float | None = None,
        target_volume: str | None = None,
    ) -> VolumeBalancePlan:
        """Delegate multi-volume routing and safe reclaim planning."""
        floor = self._critical_disk_mb if disk_floor_mb is None else disk_floor_mb
        return plan_disk_floor_reclaim(
            worktrees,
            volumes,
            disk_floor_mb=floor,
            target_volume=target_volume,
        )


__all__ = [
    "DEFAULT_PROVIDERS",
    "AdaptiveConcurrencyGovernor",
    "MultiProviderCrucibleReceipt",
    "PressureWindow",
    "ProviderBurstWindow",
    "ProviderCrucibleMetrics",
    "ProviderSpec",
    "ResourceTelemetry",
    "VolumeBalancePlan",
    "VolumeSnapshot",
    "WorktreeEntry",
    "plan_disk_floor_reclaim",
    "recommended_parallelism",
    "run_multi_provider_backpressure_crucible",
    "sample_resource_telemetry",
    "select_target_volume",
]
