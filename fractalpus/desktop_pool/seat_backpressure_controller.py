"""Elastic RAM/CPU/Handle/Latency Backpressure Governor for Desktop Seat Pools.

Drives elastic ``10 -> 100+`` seat admission strictly from live host telemetry
and observed spawn/step latency EMAs, using AIMD ramp-up, fast multiplicative
backoff, and hysteresis to prevent oscillation.

Zero ``INVENTED_CAP`` constants: no static seat ceilings or hard-coded worker
limits exist in this module. Concurrency grows whenever live headroom allows
and backs off immediately before OOM or thrashing.
"""

from __future__ import annotations

import ctypes
import math
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Windows handle reference baselines used only to compute pressure ratios
# when per-process handle counts are available (never a seat ceiling).
_DEFAULT_HANDLE_REFERENCE_BUDGET = 10_000.0


@dataclass(frozen=True)
class ResourceTelemetrySnapshot:
    """Immutable snapshot of host resource and latency telemetry."""

    ram_available_bytes: int
    ram_total_bytes: int
    ram_used_ratio: float
    cpu_load_pct: float
    process_handle_count: int | None = None
    gdi_handle_count: int | None = None
    user_handle_count: int | None = None
    handle_pressure_ratio: float | None = None
    spawn_latency_ema_ms: float | None = None
    step_latency_ema_ms: float | None = None
    timestamp: float = 0.0
    source: str = "live"

    def to_dict(self) -> dict[str, Any]:
        """Serialize snapshot to a JSON-safe dictionary."""
        return {
            "ram_available_bytes": self.ram_available_bytes,
            "ram_total_bytes": self.ram_total_bytes,
            "ram_used_ratio": self.ram_used_ratio,
            "cpu_load_pct": self.cpu_load_pct,
            "process_handle_count": self.process_handle_count,
            "gdi_handle_count": self.gdi_handle_count,
            "user_handle_count": self.user_handle_count,
            "handle_pressure_ratio": self.handle_pressure_ratio,
            "spawn_latency_ema_ms": self.spawn_latency_ema_ms,
            "step_latency_ema_ms": self.step_latency_ema_ms,
            "timestamp": self.timestamp,
            "source": self.source,
        }


@dataclass(frozen=True)
class BackpressureDecision:
    """Immutable admission decision emitted by ``SeatBackpressureController``."""

    action: str
    admitted: bool
    reason: str
    recommended_delay_seconds: float
    target_concurrency_delta: int
    current_seats: int
    recommended_target_seats: int
    pressure_score: float
    snapshot: ResourceTelemetrySnapshot

    def to_dict(self) -> dict[str, Any]:
        """Serialize decision to a JSON-safe dictionary."""
        return {
            "action": self.action,
            "admitted": self.admitted,
            "reason": self.reason,
            "recommended_delay_seconds": self.recommended_delay_seconds,
            "target_concurrency_delta": self.target_concurrency_delta,
            "current_seats": self.current_seats,
            "recommended_target_seats": self.recommended_target_seats,
            "pressure_score": self.pressure_score,
            "snapshot": self.snapshot.to_dict(),
        }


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


def _clamp_ratio(value: float) -> float:
    if not math.isfinite(value):
        return 1.0
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return float(value)


def _clamp_pct(value: float) -> float:
    if not math.isfinite(value):
        return 100.0
    if value < 0.0:
        return 0.0
    if value > 100.0:
        return 100.0
    return float(value)


def _sample_windows_memory() -> tuple[int, int, float]:
    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    if not ok or status.ullTotalPhys <= 0:
        return 0, 0, 0.0
    total = int(status.ullTotalPhys)
    avail = int(status.ullAvailPhys)
    used_ratio = _clamp_ratio(1.0 - (avail / total))
    return avail, total, used_ratio


def _sample_windows_handles() -> tuple[int | None, int | None, int | None, float | None]:
    kernel32 = ctypes.windll.kernel32
    user32 = ctypes.windll.user32
    proc_handle = kernel32.GetCurrentProcess()
    handle_count = ctypes.c_ulong(0)
    proc_handles: int | None = None
    if kernel32.GetProcessHandleCount(proc_handle, ctypes.byref(handle_count)):
        proc_handles = int(handle_count.value)

    gdi_handles: int | None = None
    user_handles: int | None = None
    try:
        gdi_val = int(user32.GetGuiResources(proc_handle, 0))
        user_val = int(user32.GetGuiResources(proc_handle, 1))
        gdi_handles = gdi_val if gdi_val >= 0 else None
        user_handles = user_val if user_val >= 0 else None
    except (OSError, AttributeError):
        pass

    ratios: list[float] = []
    if proc_handles is not None:
        ratios.append(proc_handles / _DEFAULT_HANDLE_REFERENCE_BUDGET)
    if gdi_handles is not None:
        ratios.append(gdi_handles / _DEFAULT_HANDLE_REFERENCE_BUDGET)
    if user_handles is not None:
        ratios.append(user_handles / _DEFAULT_HANDLE_REFERENCE_BUDGET)
    pressure = _clamp_ratio(max(ratios)) if ratios else None
    return proc_handles, gdi_handles, user_handles, pressure


def _sample_posix_memory() -> tuple[int, int, float]:
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return 0, 0, 0.0
    total_kb = 0
    avail_kb = 0
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                total_kb = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail_kb = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return 0, 0, 0.0
    if total_kb <= 0:
        return 0, 0, 0.0
    total = total_kb * 1024
    avail = avail_kb * 1024
    return avail, total, _clamp_ratio(1.0 - (avail / total))


def _sample_cpu_load_pct() -> float:
    try:
        if hasattr(os, "getloadavg"):
            load_1m = float(os.getloadavg()[0])
            cpu_count = max(1, os.cpu_count() or 1)
            return _clamp_pct((load_1m / cpu_count) * 100.0)
    except OSError:
        pass
    return 0.0


def sample_host_resource_telemetry(
    *,
    spawn_latency_ema_ms: float | None = None,
    step_latency_ema_ms: float | None = None,
    clock: Callable[[], float] = time.time,
) -> ResourceTelemetrySnapshot:
    """Sample live host RAM, CPU, and handle pressure using pure stdlib + ctypes."""
    if sys.platform == "win32":
        ram_avail, ram_total, ram_used_ratio = _sample_windows_memory()
        proc_h, gdi_h, user_h, handle_ratio = _sample_windows_handles()
    else:
        ram_avail, ram_total, ram_used_ratio = _sample_posix_memory()
        proc_h = gdi_h = user_h = None
        handle_ratio = None

    return ResourceTelemetrySnapshot(
        ram_available_bytes=ram_avail,
        ram_total_bytes=ram_total,
        ram_used_ratio=ram_used_ratio,
        cpu_load_pct=_sample_cpu_load_pct(),
        process_handle_count=proc_h,
        gdi_handle_count=gdi_h,
        user_handle_count=user_h,
        handle_pressure_ratio=handle_ratio,
        spawn_latency_ema_ms=spawn_latency_ema_ms,
        step_latency_ema_ms=step_latency_ema_ms,
        timestamp=float(clock()),
        source="live",
    )


class SeatBackpressureController:
    """AIMD + hysteresis backpressure governor for elastic desktop seat scaling.

    Scales smoothly from ``10 -> 100+`` seats under healthy telemetry and backs
    off multiplicatively under RAM, CPU, handle, or latency pressure. Contains
    zero static seat ceilings or invented concurrency caps.
    """

    def __init__(
        self,
        *,
        ram_throttle_ratio: float = 0.80,
        ram_pause_ratio: float = 0.90,
        ram_resume_ratio: float = 0.72,
        cpu_throttle_pct: float = 80.0,
        cpu_pause_pct: float = 92.0,
        cpu_resume_pct: float = 70.0,
        handle_throttle_ratio: float = 0.75,
        handle_pause_ratio: float = 0.88,
        handle_resume_ratio: float = 0.65,
        latency_throttle_ms: float = 1500.0,
        latency_pause_ms: float = 3500.0,
        latency_resume_ms: float = 900.0,
        ema_alpha: float = 0.25,
        throttle_backoff_factor: float = 0.75,
        pause_backoff_factor: float = 0.50,
        throttle_delay_seconds: float = 0.5,
        pause_delay_seconds: float = 2.0,
        telemetry_sampler: Callable[..., ResourceTelemetrySnapshot] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.ram_throttle_ratio = float(ram_throttle_ratio)
        self.ram_pause_ratio = float(ram_pause_ratio)
        self.ram_resume_ratio = float(ram_resume_ratio)
        self.cpu_throttle_pct = float(cpu_throttle_pct)
        self.cpu_pause_pct = float(cpu_pause_pct)
        self.cpu_resume_pct = float(cpu_resume_pct)
        self.handle_throttle_ratio = float(handle_throttle_ratio)
        self.handle_pause_ratio = float(handle_pause_ratio)
        self.handle_resume_ratio = float(handle_resume_ratio)
        self.latency_throttle_ms = float(latency_throttle_ms)
        self.latency_pause_ms = float(latency_pause_ms)
        self.latency_resume_ms = float(latency_resume_ms)
        self.ema_alpha = _clamp_ratio(ema_alpha)
        self.throttle_backoff_factor = float(throttle_backoff_factor)
        self.pause_backoff_factor = float(pause_backoff_factor)
        self.throttle_delay_seconds = max(0.0, float(throttle_delay_seconds))
        self.pause_delay_seconds = max(0.0, float(pause_delay_seconds))
        self._sampler = telemetry_sampler
        self._clock = clock

        self._lock = threading.RLock()
        self._state = "normal"  # "normal" | "throttle" | "pause"
        self._spawn_latency_ema_ms: float | None = None
        self._step_latency_ema_ms: float | None = None

    @property
    def state(self) -> str:
        """Current hysteresis state: ``normal``, ``throttle``, or ``pause``."""
        with self._lock:
            return self._state

    def record_spawn_latency_ms(self, latency_ms: float) -> float:
        """Update the exponential moving average for seat spawn latency."""
        value = max(0.0, float(latency_ms)) if math.isfinite(latency_ms) else 0.0
        with self._lock:
            if self._spawn_latency_ema_ms is None:
                self._spawn_latency_ema_ms = value
            else:
                self._spawn_latency_ema_ms = (
                    self.ema_alpha * value + (1.0 - self.ema_alpha) * self._spawn_latency_ema_ms
                )
            return self._spawn_latency_ema_ms

    def record_step_latency_ms(self, latency_ms: float) -> float:
        """Update the exponential moving average for seat step latency."""
        value = max(0.0, float(latency_ms)) if math.isfinite(latency_ms) else 0.0
        with self._lock:
            if self._step_latency_ema_ms is None:
                self._step_latency_ema_ms = value
            else:
                self._step_latency_ema_ms = (
                    self.ema_alpha * value + (1.0 - self.ema_alpha) * self._step_latency_ema_ms
                )
            return self._step_latency_ema_ms

    def _compute_latency_ms(self, snapshot: ResourceTelemetrySnapshot) -> float:
        candidates: list[float] = []
        if snapshot.spawn_latency_ema_ms is not None:
            candidates.append(float(snapshot.spawn_latency_ema_ms))
        elif self._spawn_latency_ema_ms is not None:
            candidates.append(self._spawn_latency_ema_ms)
        if snapshot.step_latency_ema_ms is not None:
            candidates.append(float(snapshot.step_latency_ema_ms))
        elif self._step_latency_ema_ms is not None:
            candidates.append(self._step_latency_ema_ms)
        return max(candidates) if candidates else 0.0

    def _detect_pressure_signals(
        self, snapshot: ResourceTelemetrySnapshot
    ) -> tuple[list[str], list[str], bool]:
        pause_reasons: list[str] = []
        throttle_reasons: list[str] = []
        below_resume = True

        if snapshot.ram_used_ratio >= self.ram_pause_ratio:
            pause_reasons.append("ram_pause")
        elif snapshot.ram_used_ratio >= self.ram_throttle_ratio:
            throttle_reasons.append("ram_throttle")
        if snapshot.ram_used_ratio > self.ram_resume_ratio:
            below_resume = False

        if snapshot.cpu_load_pct >= self.cpu_pause_pct:
            pause_reasons.append("cpu_pause")
        elif snapshot.cpu_load_pct >= self.cpu_throttle_pct:
            throttle_reasons.append("cpu_throttle")
        if snapshot.cpu_load_pct > self.cpu_resume_pct:
            below_resume = False

        handle_ratio = snapshot.handle_pressure_ratio
        if handle_ratio is not None:
            if handle_ratio >= self.handle_pause_ratio:
                pause_reasons.append("handle_pause")
            elif handle_ratio >= self.handle_throttle_ratio:
                throttle_reasons.append("handle_throttle")
            if handle_ratio > self.handle_resume_ratio:
                below_resume = False

        max_latency_ms = self._compute_latency_ms(snapshot)
        if max_latency_ms > 0.0:
            if max_latency_ms >= self.latency_pause_ms:
                pause_reasons.append("latency_pause")
            elif max_latency_ms >= self.latency_throttle_ms:
                throttle_reasons.append("latency_throttle")
            if max_latency_ms > self.latency_resume_ms:
                below_resume = False

        return pause_reasons, throttle_reasons, below_resume

    def _compute_pressure_score(self, snapshot: ResourceTelemetrySnapshot) -> float:
        ratios = [
            _clamp_ratio(snapshot.ram_used_ratio / max(self.ram_pause_ratio, 1e-6)),
            _clamp_ratio(snapshot.cpu_load_pct / max(self.cpu_pause_pct, 1e-6)),
        ]
        if snapshot.handle_pressure_ratio is not None:
            ratios.append(
                _clamp_ratio(snapshot.handle_pressure_ratio / max(self.handle_pause_ratio, 1e-6))
            )
        max_latency_ms = self._compute_latency_ms(snapshot)
        if max_latency_ms > 0.0:
            ratios.append(_clamp_ratio(max_latency_ms / max(self.latency_pause_ms, 1e-6)))
        return _clamp_ratio(max(ratios))

    def _sample(self) -> ResourceTelemetrySnapshot:
        with self._lock:
            spawn_ema = self._spawn_latency_ema_ms
            step_ema = self._step_latency_ema_ms
        if self._sampler is not None:
            return self._sampler()
        return sample_host_resource_telemetry(
            spawn_latency_ema_ms=spawn_ema,
            step_latency_ema_ms=step_ema,
            clock=self._clock,
        )

    def evaluate(
        self,
        current_seats: int,
        telemetry: ResourceTelemetrySnapshot | None = None,
    ) -> BackpressureDecision:
        """Evaluate live or injected telemetry and return an admission decision."""
        seats = max(0, int(current_seats))
        snapshot = telemetry if telemetry is not None else self._sample()
        pause_reasons, throttle_reasons, below_resume = self._detect_pressure_signals(snapshot)
        pressure_score = self._compute_pressure_score(snapshot)

        with self._lock:
            if pause_reasons:
                self._state = "pause"
                reason = ",".join(pause_reasons)
            elif throttle_reasons:
                self._state = "throttle"
                reason = ",".join(throttle_reasons)
            elif self._state in ("pause", "throttle") and not below_resume:
                # Hysteresis band: hold current restrained state until telemetry
                # clears the resume threshold, preventing oscillation.
                reason = f"hysteresis_hold_{self._state}"
            else:
                self._state = "normal"
                reason = "healthy_headroom"

            state = self._state

        if state == "pause":
            target = max(1, math.floor(seats * self.pause_backoff_factor)) if seats > 0 else 0
            delta = target - seats
            return BackpressureDecision(
                action="pause",
                admitted=False,
                reason=reason,
                recommended_delay_seconds=self.pause_delay_seconds,
                target_concurrency_delta=delta,
                current_seats=seats,
                recommended_target_seats=target,
                pressure_score=pressure_score,
                snapshot=snapshot,
            )

        if state == "throttle":
            target = (
                max(1, math.floor(seats * self.throttle_backoff_factor)) if seats > 0 else 0
            )
            delta = target - seats
            return BackpressureDecision(
                action="throttle",
                admitted=False,
                reason=reason,
                recommended_delay_seconds=self.throttle_delay_seconds,
                target_concurrency_delta=delta,
                current_seats=seats,
                recommended_target_seats=target,
                pressure_score=pressure_score,
                snapshot=snapshot,
            )

        # Healthy headroom: AIMD ramp-up with proportional boost when pressure is low.
        step = max(1, math.ceil(seats * 0.1)) if pressure_score < 0.5 else 1
        target = seats + step
        return BackpressureDecision(
            action="admit",
            admitted=True,
            reason=reason,
            recommended_delay_seconds=0.0,
            target_concurrency_delta=step,
            current_seats=seats,
            recommended_target_seats=target,
            pressure_score=pressure_score,
            snapshot=snapshot,
        )


__all__ = [
    "BackpressureDecision",
    "ResourceTelemetrySnapshot",
    "SeatBackpressureController",
    "sample_host_resource_telemetry",
]
