"""Host-telemetry AIMD concurrency governor for Ghost Hands.

Implements additive-increase, multiplicative-decrease (AIMD) concurrency
scaling driven by live host memory/CPU telemetry and HTTP 429 Retry-After
signals. Concurrency scales additively with no upper ceiling (#unlimited).
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class HostTelemetry:
    """Snapshot of host memory, CPU, and optional GPU/VRAM/thermal availability."""

    free_ram_mb: float
    total_ram_mb: float
    cpu_percent: float
    timestamp: float
    source: str
    free_vram_mb: float | None = None
    total_vram_mb: float | None = None
    gpu_temp_c: float | None = None
    cuda_available: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "free_ram_mb": self.free_ram_mb,
            "total_ram_mb": self.total_ram_mb,
            "cpu_percent": self.cpu_percent,
            "timestamp": self.timestamp,
            "source": self.source,
            "free_vram_mb": self.free_vram_mb,
            "total_vram_mb": self.total_vram_mb,
            "gpu_temp_c": self.gpu_temp_c,
            "cuda_available": self.cuda_available,
        }


def _probe_windows_memory() -> tuple[float, float] | None:
    """Read free and total physical RAM on Windows via GlobalMemoryStatusEx."""
    if sys.platform != "win32":
        return None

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
    ok = kernel32.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    if not ok:
        return None
    bytes_per_mb = 1024.0 * 1024.0
    return (
        float(status.ullAvailPhys) / bytes_per_mb,
        float(status.ullTotalPhys) / bytes_per_mb,
    )


def _probe_linux_meminfo() -> tuple[float, float] | None:
    """Read free/available and total RAM from /proc/meminfo on Linux."""
    if not os.path.exists("/proc/meminfo"):
        return None
    values_kb: dict[str, float] = {}
    with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if ":" not in line:
                continue
            key, rest = line.split(":", 1)
            parts = rest.strip().split()
            if not parts:
                continue
            try:
                values_kb[key.strip()] = float(parts[0])
            except ValueError:
                continue
    total_kb = values_kb.get("MemTotal")
    if total_kb is None:
        return None
    avail_kb = values_kb.get("MemAvailable", values_kb.get("MemFree", 0.0))
    return (avail_kb / 1024.0, total_kb / 1024.0)


def _probe_linux_cpu_percent() -> float | None:
    """Estimate instantaneous CPU busy percent from /proc/stat."""
    if not os.path.exists("/proc/stat"):
        return None
    with open("/proc/stat", "r", encoding="utf-8", errors="replace") as fh:
        first = fh.readline()
    if not first.startswith("cpu "):
        return None
    parts = first.split()[1:]
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    total = sum(nums)
    if total <= 0.0:
        return None
    idle = nums[3] + (nums[4] if len(nums) > 4 else 0.0)
    busy_pct = 100.0 * (1.0 - (idle / total))
    return max(0.0, min(100.0, busy_pct))


def _probe_loadavg_cpu_percent() -> float:
    """Approximate CPU utilization percentage from os.getloadavg when available."""
    try:
        load1, _, _ = os.getloadavg()
        cpus = max(1, os.cpu_count() or 1)
        return max(0.0, min(100.0, (load1 / float(cpus)) * 100.0))
    except (AttributeError, OSError):
        return 0.0


def probe_host_telemetry(clock: Callable[[], float] | None = None) -> HostTelemetry:
    """Probe host RAM and CPU telemetry using psutil or OS/stdlib fallbacks.

    Never raises; falls back cleanly to safe default values on failure.
    """
    now_fn = clock if clock is not None else time.time
    try:
        ts = float(now_fn())
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _LOG.debug("telemetry clock callback failed, falling back to time.time: %s", exc)
        ts = time.time()

    try:
        import psutil  # type: ignore[import-not-found]

        vm = psutil.virtual_memory()
        free_ram_mb = float(vm.available) / (1024.0 * 1024.0)
        total_ram_mb = float(vm.total) / (1024.0 * 1024.0)
        cpu_percent = float(psutil.cpu_percent(interval=None))
        return HostTelemetry(
            free_ram_mb=max(0.0, free_ram_mb),
            total_ram_mb=max(0.0, total_ram_mb),
            cpu_percent=max(0.0, min(100.0, cpu_percent)),
            timestamp=ts,
            source="psutil",
        )
    except (ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
        _LOG.debug("psutil telemetry probe unavailable: %s", exc)

    try:
        win_mem = _probe_windows_memory()
        if win_mem is not None:
            free_mb, total_mb = win_mem
            return HostTelemetry(
                free_ram_mb=max(0.0, free_mb),
                total_ram_mb=max(0.0, total_mb),
                cpu_percent=_probe_loadavg_cpu_percent(),
                timestamp=ts,
                source="windows_ctypes",
            )
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
        _LOG.debug("windows ctypes telemetry probe failed: %s", exc)

    try:
        linux_mem = _probe_linux_meminfo()
        if linux_mem is not None:
            free_mb, total_mb = linux_mem
            cpu_pct = _probe_linux_cpu_percent()
            if cpu_pct is None:
                cpu_pct = _probe_loadavg_cpu_percent()
            return HostTelemetry(
                free_ram_mb=max(0.0, free_mb),
                total_ram_mb=max(0.0, total_mb),
                cpu_percent=cpu_pct,
                timestamp=ts,
                source="linux_proc",
            )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        _LOG.debug("linux proc telemetry probe failed: %s", exc)

    return HostTelemetry(
        free_ram_mb=0.0,
        total_ram_mb=0.0,
        cpu_percent=_probe_loadavg_cpu_percent(),
        timestamp=ts,
        source="stdlib_fallback",
    )


@dataclass(frozen=True)
class AimdDecision:
    """Single concurrency scaling decision produced by AimdConcurrencyGovernor."""

    timestamp: float
    action: str
    previous_concurrency: int
    new_concurrency: int
    reason: str
    pressure_sources: tuple[str, ...]
    retry_after_seconds: float | None
    telemetry: HostTelemetry

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "action": self.action,
            "previous_concurrency": self.previous_concurrency,
            "new_concurrency": self.new_concurrency,
            "reason": self.reason,
            "pressure_sources": list(self.pressure_sources),
            "retry_after_seconds": self.retry_after_seconds,
            "telemetry": self.telemetry.to_dict(),
        }


class AimdConcurrencyGovernor:
    """Thread-safe AIMD concurrency governor with no upper ceiling."""

    def __init__(
        self,
        *,
        initial_concurrency: int = 1,
        additive_step: int = 1,
        backoff_factor: float = 0.5,
        min_free_ram_mb: float = 1024.0,
        max_cpu_percent: float = 85.0,
        min_free_vram_mb: float | None = None,
        max_gpu_temp_c: float | None = None,
        telemetry_probe: Callable[[], HostTelemetry] | None = None,
        clock: Callable[[], float] | None = None,
        history_limit: int = 200,
    ) -> None:
        if initial_concurrency < 1:
            raise ValueError("initial_concurrency must be >= 1")
        if additive_step < 1:
            raise ValueError("additive_step must be >= 1")
        if not (0.0 < backoff_factor < 1.0):
            raise ValueError("backoff_factor must be strictly between 0 and 1")
        if min_free_vram_mb is not None and min_free_vram_mb < 0.0:
            raise ValueError("min_free_vram_mb must be >= 0")
        if max_gpu_temp_c is not None and max_gpu_temp_c <= 0.0:
            raise ValueError("max_gpu_temp_c must be > 0")
        if history_limit < 1:
            raise ValueError("history_limit must be >= 1")

        self._lock = threading.Lock()
        self._current_concurrency: int = int(initial_concurrency)
        self._additive_step: int = int(additive_step)
        self._backoff_factor: float = float(backoff_factor)
        self._min_free_ram_mb: float = float(min_free_ram_mb)
        self._max_cpu_percent: float = float(max_cpu_percent)
        self._min_free_vram_mb: float | None = (
            float(min_free_vram_mb) if min_free_vram_mb is not None else None
        )
        self._max_gpu_temp_c: float | None = (
            float(max_gpu_temp_c) if max_gpu_temp_c is not None else None
        )
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self._telemetry_probe: Callable[[], HostTelemetry] = (
            telemetry_probe
            if telemetry_probe is not None
            else (lambda: probe_host_telemetry(clock=self._clock))
        )
        self._cooldown_until: float = 0.0
        self._history_limit: int = int(history_limit)
        self._history: deque[AimdDecision] = deque(maxlen=self._history_limit)

    @property
    def current_concurrency(self) -> int:
        with self._lock:
            return self._current_concurrency

    @property
    def cooldown_until(self) -> float:
        with self._lock:
            return self._cooldown_until

    def is_in_cooldown(self) -> bool:
        now = float(self._clock())
        with self._lock:
            return now < self._cooldown_until

    def _safe_probe(self) -> HostTelemetry:
        try:
            return self._telemetry_probe()
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
            _LOG.debug("custom telemetry probe failed, using default probe: %s", exc)
            return probe_host_telemetry(clock=self._clock)

    def _pressure_sources(self, telemetry: HostTelemetry) -> tuple[str, ...]:
        sources: list[str] = []
        if telemetry.free_ram_mb < self._min_free_ram_mb:
            sources.append("ram_pressure")
        if telemetry.cpu_percent > self._max_cpu_percent:
            sources.append("cpu_pressure")
        if (
            self._min_free_vram_mb is not None
            and telemetry.cuda_available
            and telemetry.free_vram_mb is not None
            and telemetry.free_vram_mb < self._min_free_vram_mb
        ):
            sources.append("vram_pressure")
        if (
            self._max_gpu_temp_c is not None
            and telemetry.gpu_temp_c is not None
            and telemetry.gpu_temp_c >= self._max_gpu_temp_c
        ):
            sources.append("gpu_thermal_pressure")
        return tuple(sources)

    def _record_decision(self, decision: AimdDecision) -> AimdDecision:
        self._history.append(decision)
        return decision

    def evaluate(self, telemetry: HostTelemetry | None = None) -> AimdDecision:
        """Sample host telemetry (or use explicit snapshot) and apply AIMD scaling rules."""
        snap = telemetry if telemetry is not None else self._safe_probe()
        now = float(self._clock())
        pressure = self._pressure_sources(snap)

        with self._lock:
            prev = self._current_concurrency
            if pressure:
                new_val = max(1, int(prev * self._backoff_factor))
                self._current_concurrency = new_val
                remaining = (
                    max(0.0, self._cooldown_until - now)
                    if now < self._cooldown_until
                    else None
                )
                decision = AimdDecision(
                    timestamp=now,
                    action="backoff",
                    previous_concurrency=prev,
                    new_concurrency=new_val,
                    reason=f"resource_pressure:{','.join(pressure)}",
                    pressure_sources=pressure,
                    retry_after_seconds=remaining,
                    telemetry=snap,
                )
                return self._record_decision(decision)

            if now < self._cooldown_until:
                remaining = max(0.0, self._cooldown_until - now)
                decision = AimdDecision(
                    timestamp=now,
                    action="hold",
                    previous_concurrency=prev,
                    new_concurrency=prev,
                    reason="http_429_cooldown_active",
                    pressure_sources=("http_429_cooldown",),
                    retry_after_seconds=remaining,
                    telemetry=snap,
                )
                return self._record_decision(decision)

            new_val = prev + self._additive_step
            self._current_concurrency = new_val
            decision = AimdDecision(
                timestamp=now,
                action="scale_up",
                previous_concurrency=prev,
                new_concurrency=new_val,
                reason="healthy_headroom",
                pressure_sources=(),
                retry_after_seconds=None,
                telemetry=snap,
            )
            return self._record_decision(decision)

    def record_http_429(
        self,
        retry_after_seconds: float = 5.0,
        *,
        reason: str = "http_429",
        telemetry: HostTelemetry | None = None,
    ) -> AimdDecision:
        """Apply immediate multiplicative backoff and start a Retry-After cooldown."""
        snap = telemetry if telemetry is not None else self._safe_probe()
        now = float(self._clock())
        retry_after = max(0.0, float(retry_after_seconds))

        with self._lock:
            prev = self._current_concurrency
            new_val = max(1, int(prev * self._backoff_factor))
            self._current_concurrency = new_val
            self._cooldown_until = max(self._cooldown_until, now + retry_after)
            decision = AimdDecision(
                timestamp=now,
                action="backoff",
                previous_concurrency=prev,
                new_concurrency=new_val,
                reason=reason,
                pressure_sources=("http_429",),
                retry_after_seconds=retry_after,
                telemetry=snap,
            )
            return self._record_decision(decision)

    def recent_decisions(self, limit: int = 50) -> list[AimdDecision]:
        """Return up to ``limit`` most recent decisions in chronological order."""
        if limit <= 0:
            return []
        with self._lock:
            if limit >= len(self._history):
                return list(self._history)
            return list(self._history)[-limit:]

    def to_dict(self) -> dict[str, Any]:
        """Serialize governor configuration, live state, and recent history."""
        now = float(self._clock())
        with self._lock:
            return {
                "current_concurrency": self._current_concurrency,
                "additive_step": self._additive_step,
                "backoff_factor": self._backoff_factor,
                "min_free_ram_mb": self._min_free_ram_mb,
                "max_cpu_percent": self._max_cpu_percent,
                "min_free_vram_mb": self._min_free_vram_mb,
                "max_gpu_temp_c": self._max_gpu_temp_c,
                "cooldown_until": self._cooldown_until,
                "in_cooldown": now < self._cooldown_until,
                "history_limit": self._history_limit,
                "recent_decisions": [d.to_dict() for d in self._history],
            }


def create_seat_autoscaler_loop(**kwargs: Any) -> Any:
    """Create a closed-loop AIMD elastic seat autoscaler bound to this governor module."""
    from fractalpus.ghost_hands.seat_autoscaler import AimdSeatAutoscalerLoop

    return AimdSeatAutoscalerLoop(**kwargs)
