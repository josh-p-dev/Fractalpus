"""Live OS RAM/CPU/429 backpressure wave governor (zero invented static caps).

Computes safe wave admission concurrency strictly from live physical OS RAM
headroom, CPU utilization pressure, and API 429 / ``Retry-After`` backoff
windows. Persists atomic telemetry and decision receipts via
``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import ctypes
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

try:
    import psutil  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional dependency
    psutil = None


DEFAULT_MIN_RAM_HEADROOM_GB: float = 2.0
DEFAULT_PER_SLOT_RAM_GB: float = 0.75
DEFAULT_CPU_PAUSE_THRESHOLD: float = 90.0
DEFAULT_BASE_BACKOFF_SEC: float = 1.0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_non_negative(value: float | None, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num) or num < 0.0:
        return default
    return num


def _windows_memory_gb() -> tuple[float, float] | None:
    """Return ``(free_ram_gb, total_ram_gb)`` via Win32 GlobalMemoryStatusEx."""
    if os.name != "nt":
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

    try:
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
            return None
        gib = float(1024**3)
        return (status.ullAvailPhys / gib, status.ullTotalPhys / gib)
    except OSError:
        return None


def _proc_meminfo_gb() -> tuple[float, float] | None:
    """Return ``(free_ram_gb, total_ram_gb)`` from ``/proc/meminfo`` on POSIX."""
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    try:
        total_kb = 0.0
        avail_kb = 0.0
        for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("MemTotal:"):
                total_kb = float(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail_kb = float(line.split()[1])
        if total_kb <= 0.0:
            return None
        kib_per_gib = float(1024**2)
        return (avail_kb / kib_per_gib, total_kb / kib_per_gib)
    except (OSError, ValueError, IndexError):
        return None


def _posix_cpu_percent(cpu_count: int) -> float | None:
    getloadavg = getattr(os, "getloadavg", None)
    if getloadavg is None:
        return None
    try:
        load_1m = float(getloadavg()[0])
    except OSError:
        return None
    return min(100.0, max(0.0, (load_1m / max(1, cpu_count)) * 100.0))


@dataclass(frozen=True)
class TelemetrySnapshot:
    """Point-in-time OS resource and API rate-limit telemetry."""

    free_ram_gb: float
    total_ram_gb: float
    cpu_percent: float
    cpu_count: int
    retry_after_sec: float
    observed_at_utc: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "free_ram_gb": round(self.free_ram_gb, 3),
            "total_ram_gb": round(self.total_ram_gb, 3),
            "cpu_percent": round(self.cpu_percent, 2),
            "cpu_count": self.cpu_count,
            "retry_after_sec": round(self.retry_after_sec, 3),
            "observed_at_utc": self.observed_at_utc,
            "source": self.source,
        }


@dataclass(frozen=True)
class WaveAdmissionDecision:
    """Admission decision computed strictly from physical OS headroom and 429 windows."""

    admitted_slots: int
    can_spawn: bool
    throttled: bool
    reason: str
    backoff_sec: float
    ram_budget_slots: int
    cpu_headroom_factor: float
    free_ram_gb: float
    min_ram_headroom_gb: float
    per_slot_ram_gb: float
    cpu_percent: float
    retry_after_sec: float
    active_slots: int
    requested_slots: int | None
    observed_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted_slots": self.admitted_slots,
            "can_spawn": self.can_spawn,
            "throttled": self.throttled,
            "reason": self.reason,
            "backoff_sec": round(self.backoff_sec, 3),
            "ram_budget_slots": self.ram_budget_slots,
            "cpu_headroom_factor": round(self.cpu_headroom_factor, 4),
            "free_ram_gb": round(self.free_ram_gb, 3),
            "min_ram_headroom_gb": round(self.min_ram_headroom_gb, 3),
            "per_slot_ram_gb": round(self.per_slot_ram_gb, 3),
            "cpu_percent": round(self.cpu_percent, 2),
            "retry_after_sec": round(self.retry_after_sec, 3),
            "active_slots": self.active_slots,
            "requested_slots": self.requested_slots,
            "observed_at_utc": self.observed_at_utc,
        }


def probe_live_os_telemetry(*, retry_after_sec: float = 0.0) -> TelemetrySnapshot:
    """Probe live OS RAM/CPU headroom without inventing synthetic values."""
    cpu_count = max(1, os.cpu_count() or 1)
    retry_after = _sanitize_non_negative(retry_after_sec)
    observed_at = _utc_now_iso()

    if psutil is not None:
        try:
            vm = psutil.virtual_memory()
            gib = float(1024**3)
            free_ram = vm.available / gib
            total_ram = vm.total / gib
            cpu_pct = float(psutil.cpu_percent(interval=None))
            return TelemetrySnapshot(
                free_ram_gb=_sanitize_non_negative(free_ram),
                total_ram_gb=_sanitize_non_negative(total_ram),
                cpu_percent=_sanitize_non_negative(cpu_pct),
                cpu_count=cpu_count,
                retry_after_sec=retry_after,
                observed_at_utc=observed_at,
                source="psutil",
            )
        except (OSError, RuntimeError, ValueError):
            pass

    mem = _windows_memory_gb() or _proc_meminfo_gb()
    free_ram_gb, total_ram_gb = mem if mem is not None else (0.0, 0.0)
    cpu_pct_opt = _posix_cpu_percent(cpu_count)
    source = "os_native" if mem is not None else "unavailable"
    return TelemetrySnapshot(
        free_ram_gb=_sanitize_non_negative(free_ram_gb),
        total_ram_gb=_sanitize_non_negative(total_ram_gb),
        cpu_percent=_sanitize_non_negative(cpu_pct_opt, 0.0),
        cpu_count=cpu_count,
        retry_after_sec=retry_after,
        observed_at_utc=observed_at,
        source=source,
    )


def persist_decision_receipt(path: Path | str, decision: WaveAdmissionDecision) -> Path:
    """Atomically write a wave admission decision receipt using ``fs_atomic``."""
    target = Path(path)
    atomic_write_json(target, decision.to_dict())
    return target


class OSBackpressureWaveGovernor:
    """Compute wave admission strictly from live RAM, CPU, and 429 ``Retry-After``."""

    def __init__(
        self,
        *,
        min_ram_headroom_gb: float = DEFAULT_MIN_RAM_HEADROOM_GB,
        per_slot_ram_gb: float = DEFAULT_PER_SLOT_RAM_GB,
        cpu_pause_threshold: float = DEFAULT_CPU_PAUSE_THRESHOLD,
        base_backoff_sec: float = DEFAULT_BASE_BACKOFF_SEC,
        receipt_path: Path | str | None = None,
    ) -> None:
        self.min_ram_headroom_gb = _sanitize_non_negative(
            min_ram_headroom_gb, DEFAULT_MIN_RAM_HEADROOM_GB
        )
        per_slot = _sanitize_non_negative(per_slot_ram_gb, DEFAULT_PER_SLOT_RAM_GB)
        self.per_slot_ram_gb = per_slot if per_slot > 0.0 else DEFAULT_PER_SLOT_RAM_GB
        threshold = _sanitize_non_negative(cpu_pause_threshold, DEFAULT_CPU_PAUSE_THRESHOLD)
        self.cpu_pause_threshold = threshold if threshold > 0.0 else DEFAULT_CPU_PAUSE_THRESHOLD
        self.base_backoff_sec = _sanitize_non_negative(base_backoff_sec, DEFAULT_BASE_BACKOFF_SEC)
        self.receipt_path = Path(receipt_path) if receipt_path is not None else None

    def evaluate(
        self,
        *,
        requested_slots: int | None = None,
        active_slots: int = 0,
        free_ram_gb: float | None = None,
        cpu_percent: float | None = None,
        retry_after_sec: float | None = None,
        persist: bool = False,
    ) -> WaveAdmissionDecision:
        """Evaluate safe wave admission without any static worker ceiling."""
        needs_probe = free_ram_gb is None or cpu_percent is None
        snap = (
            probe_live_os_telemetry(retry_after_sec=_sanitize_non_negative(retry_after_sec))
            if needs_probe
            else None
        )
        free_ram = (
            _sanitize_non_negative(free_ram_gb)
            if free_ram_gb is not None
            else (snap.free_ram_gb if snap is not None else 0.0)
        )
        cpu_pct = (
            _sanitize_non_negative(cpu_percent)
            if cpu_percent is not None
            else (snap.cpu_percent if snap is not None else 0.0)
        )
        retry_after = _sanitize_non_negative(retry_after_sec)
        active = max(0, int(active_slots))
        req = max(0, int(requested_slots)) if requested_slots is not None else None
        observed_at = snap.observed_at_utc if snap is not None else _utc_now_iso()

        usable_ram_gb = max(0.0, free_ram - self.min_ram_headroom_gb)
        ram_budget_slots = int(usable_ram_gb // self.per_slot_ram_gb)

        if cpu_pct >= self.cpu_pause_threshold:
            cpu_factor = 0.0
        else:
            cpu_factor = (self.cpu_pause_threshold - cpu_pct) / self.cpu_pause_threshold

        throttled = False
        can_spawn = True
        backoff_sec = 0.0
        reason = "headroom_available"
        admitted_slots = 0

        if retry_after > 0.0:
            throttled = True
            can_spawn = False
            backoff_sec = round(retry_after, 3)
            reason = "rate_limit_backoff_active"
        elif free_ram < self.min_ram_headroom_gb:
            throttled = True
            can_spawn = False
            deficit_ratio = (self.min_ram_headroom_gb - free_ram) / max(
                0.5, self.min_ram_headroom_gb
            )
            backoff_sec = round(
                max(self.base_backoff_sec, self.base_backoff_sec * (1.0 + deficit_ratio * 2.0)),
                3,
            )
            reason = "ram_below_headroom"
        elif cpu_pct >= self.cpu_pause_threshold:
            throttled = True
            can_spawn = False
            backoff_sec = round(max(self.base_backoff_sec, self.base_backoff_sec * 2.0), 3)
            reason = "cpu_saturated"
        else:
            physical_slots = int(ram_budget_slots * cpu_factor)
            if ram_budget_slots > 0 and cpu_factor > 0.0 and physical_slots == 0:
                physical_slots = 1
            admitted_slots = min(req, physical_slots) if req is not None else physical_slots
            can_spawn = admitted_slots > 0 or ram_budget_slots > 0

        decision = WaveAdmissionDecision(
            admitted_slots=admitted_slots,
            can_spawn=can_spawn,
            throttled=throttled,
            reason=reason,
            backoff_sec=backoff_sec,
            ram_budget_slots=ram_budget_slots,
            cpu_headroom_factor=cpu_factor,
            free_ram_gb=free_ram,
            min_ram_headroom_gb=self.min_ram_headroom_gb,
            per_slot_ram_gb=self.per_slot_ram_gb,
            cpu_percent=cpu_pct,
            retry_after_sec=retry_after,
            active_slots=active,
            requested_slots=req,
            observed_at_utc=observed_at,
        )

        if persist and self.receipt_path is not None:
            persist_decision_receipt(self.receipt_path, decision)

        return decision


def evaluate_wave_admission(
    *,
    free_ram_gb: float | None = None,
    min_ram_headroom_gb: float = DEFAULT_MIN_RAM_HEADROOM_GB,
    per_slot_ram_gb: float = DEFAULT_PER_SLOT_RAM_GB,
    cpu_percent: float | None = None,
    cpu_pause_threshold: float = DEFAULT_CPU_PAUSE_THRESHOLD,
    retry_after_sec: float = 0.0,
    active_slots: int = 0,
    requested_slots: int | None = None,
    base_backoff_sec: float = DEFAULT_BASE_BACKOFF_SEC,
    receipt_path: Path | str | None = None,
    persist: bool = False,
) -> dict[str, Any]:
    """Evaluate wave admission and return a JSON-serializable telemetry dict."""
    governor = OSBackpressureWaveGovernor(
        min_ram_headroom_gb=min_ram_headroom_gb,
        per_slot_ram_gb=per_slot_ram_gb,
        cpu_pause_threshold=cpu_pause_threshold,
        base_backoff_sec=base_backoff_sec,
        receipt_path=receipt_path,
    )
    return governor.evaluate(
        requested_slots=requested_slots,
        active_slots=active_slots,
        free_ram_gb=free_ram_gb,
        cpu_percent=cpu_percent,
        retry_after_sec=retry_after_sec,
        persist=persist,
    ).to_dict()
