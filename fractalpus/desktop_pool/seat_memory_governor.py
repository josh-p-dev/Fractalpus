"""Pure-stdlib hardware-pressure seat memory & watermark governor.

Governs multi-seat admission, RSS watermark alerts, and idle-seat reclamation
strictly from live OS memory/CPU/latency/429 ``Retry-After`` pressure telemetry
with zero static seat caps or invented concurrency limits.
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_VALID_WATERMARK_LEVELS = frozenset(
    {"healthy", "elevated", "high", "critical", "rate_limited"}
)
_VALID_GOVERNOR_DECISIONS = frozenset({"admit", "throttle", "backoff"})

_DEFAULT_ELEVATED_PCT = 70.0
_DEFAULT_HIGH_PCT = 85.0
_DEFAULT_CRITICAL_PCT = 95.0
_DEFAULT_CPU_THROTTLE_PCT = 85.0
_DEFAULT_LATENCY_THROTTLE_MS = 250.0
_DEFAULT_MIN_IDLE_SECONDS = 30.0
_BASE_RATE_LIMIT_DELAY_MS = 250
_ELEVATED_BASE_DELAY_MS = 100
_HIGH_BASE_DELAY_MS = 350
_CRITICAL_BASE_DELAY_MS = 1000


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def _require_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if result < 0.0:
        raise ValueError(f"{name} must be >= 0.0, got {result}")
    return result


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str, got {type(value).__name__}")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{name} must be a non-empty string")
    return stripped


@dataclass(frozen=True)
class SeatMemorySample:
    """Immutable RSS and idleness sample for a single desktop seat."""

    seat_id: str
    rss_bytes: int
    idle_seconds: float
    active: bool
    desktop_index: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "seat_id", _require_non_empty_str(self.seat_id, "seat_id"))
        object.__setattr__(self, "rss_bytes", _require_int(self.rss_bytes, "rss_bytes"))
        object.__setattr__(
            self, "idle_seconds", _require_float(self.idle_seconds, "idle_seconds")
        )
        object.__setattr__(self, "active", _require_bool(self.active, "active"))
        object.__setattr__(
            self, "desktop_index", _require_int(self.desktop_index, "desktop_index")
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict copy of this sample."""
        return asdict(self)


@dataclass(frozen=True)
class SeatGovernorDecision:
    """Immutable admission and reclamation decision from ``SeatMemoryGovernor``."""

    watermark_level: str
    decision: str
    requested_seats: int
    admitted_seats: int
    recommended_delay_ms: int
    reclaim_seat_ids: tuple[str, ...]
    reclaimable_bytes: int
    ram_used_pct: float
    cpu_used_pct: float
    latency_ms: float
    retry_after_ms: int
    rate_limited: bool
    total_rss_bytes: int
    pressure_reasons: tuple[str, ...]
    has_invented_cap: bool = False

    def __post_init__(self) -> None:
        if self.watermark_level not in _VALID_WATERMARK_LEVELS:
            raise ValueError(
                f"watermark_level must be one of {sorted(_VALID_WATERMARK_LEVELS)}, "
                f"got {self.watermark_level!r}"
            )
        if self.decision not in _VALID_GOVERNOR_DECISIONS:
            raise ValueError(
                f"decision must be one of {sorted(_VALID_GOVERNOR_DECISIONS)}, "
                f"got {self.decision!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict copy of this decision."""
        data = asdict(self)
        data["reclaim_seat_ids"] = list(self.reclaim_seat_ids)
        data["pressure_reasons"] = list(self.pressure_reasons)
        return data


def read_host_memory_pressure() -> dict[str, Any]:
    """Read live host RAM pressure via pure-stdlib OS probes.

    Uses ``GlobalMemoryStatusEx`` on Windows and ``/proc/meminfo`` on Linux.
    Returns ``source="unavailable"`` when no supported OS probe succeeds.
    """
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
                total = int(stat.ullTotalPhys)
                avail = int(stat.ullAvailPhys)
                pct = ((total - avail) / total * 100.0) if total > 0 else 0.0
                return {
                    "ram_used_pct": round(min(max(pct, 0.0), 100.0), 2),
                    "total_bytes": total,
                    "available_bytes": avail,
                    "source": "windows_global_memory_status_ex",
                }
        except (OSError, AttributeError, ValueError):
            pass

    proc_meminfo = Path("/proc/meminfo")
    if proc_meminfo.is_file():
        try:
            values: dict[str, int] = {}
            for line in proc_meminfo.read_text(encoding="utf-8").splitlines():
                parts = line.split(":")
                if len(parts) != 2:
                    continue
                key = parts[0].strip()
                tokens = parts[1].strip().split()
                if tokens and tokens[0].isdigit():
                    values[key] = int(tokens[0]) * 1024
            total = values.get("MemTotal", 0)
            avail = values.get("MemAvailable", values.get("MemFree", 0))
            if total > 0:
                pct = (total - avail) / total * 100.0
                return {
                    "ram_used_pct": round(min(max(pct, 0.0), 100.0), 2),
                    "total_bytes": total,
                    "available_bytes": avail,
                    "source": "linux_proc_meminfo",
                }
        except (OSError, ValueError):
            pass

    return {
        "ram_used_pct": 0.0,
        "total_bytes": 0,
        "available_bytes": 0,
        "source": "unavailable",
    }


def select_reclaim_candidates(
    seats: Sequence[SeatMemorySample],
    *,
    reclaim_target_bytes: int = 0,
    min_idle_seconds: float = _DEFAULT_MIN_IDLE_SECONDS,
) -> tuple[str, ...]:
    """Select deterministic idle-seat reclamation candidates.

    Only inactive seats with ``idle_seconds >= min_idle_seconds`` are eligible.
    Candidates are ordered by ``(-idle_seconds, -rss_bytes, seat_id)``.
    When ``reclaim_target_bytes > 0``, stops once cumulative RSS meets or
    exceeds the target.
    """
    target = _require_int(reclaim_target_bytes, "reclaim_target_bytes")
    min_idle = _require_float(min_idle_seconds, "min_idle_seconds")

    eligible = [
        sample
        for sample in seats
        if not sample.active and sample.idle_seconds >= min_idle
    ]
    eligible.sort(key=lambda s: (-s.idle_seconds, -s.rss_bytes, s.seat_id))

    selected: list[str] = []
    reclaimed = 0
    for sample in eligible:
        selected.append(sample.seat_id)
        reclaimed += sample.rss_bytes
        if target > 0 and reclaimed >= target:
            break
    return tuple(selected)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".seat_governor_",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class SeatMemoryGovernor:
    """Hardware-pressure seat admission and RSS watermark governor."""

    def __init__(
        self,
        *,
        elevated: float = _DEFAULT_ELEVATED_PCT,
        high: float = _DEFAULT_HIGH_PCT,
        critical: float = _DEFAULT_CRITICAL_PCT,
        cpu_throttle_pct: float = _DEFAULT_CPU_THROTTLE_PCT,
        latency_throttle_ms: float = _DEFAULT_LATENCY_THROTTLE_MS,
        min_idle_seconds: float = _DEFAULT_MIN_IDLE_SECONDS,
        state_path: str | Path | None = None,
    ) -> None:
        self.elevated = _require_float(elevated, "elevated")
        self.high = _require_float(high, "high")
        self.critical = _require_float(critical, "critical")
        if not (0.0 < self.elevated <= self.high <= self.critical <= 100.0):
            raise ValueError(
                "Watermarks must satisfy 0 < elevated <= high <= critical <= 100, "
                f"got elevated={self.elevated}, high={self.high}, critical={self.critical}"
            )
        self.cpu_throttle_pct = _require_float(cpu_throttle_pct, "cpu_throttle_pct")
        self.latency_throttle_ms = _require_float(
            latency_throttle_ms, "latency_throttle_ms"
        )
        self.min_idle_seconds = _require_float(min_idle_seconds, "min_idle_seconds")
        self._state_path: Path | None = (
            Path(state_path) if state_path is not None else None
        )

    def evaluate_admission(
        self,
        requested_seats: int,
        *,
        ram_used_pct: float = 0.0,
        cpu_used_pct: float = 0.0,
        latency_ms: float = 0.0,
        retry_after_ms: int = 0,
        rate_limited: bool = False,
        seats: Sequence[SeatMemorySample] = (),
    ) -> SeatGovernorDecision:
        """Evaluate seat admission and reclamation from live pressure signals."""
        req = _require_int(requested_seats, "requested_seats")
        ram_pct = _require_float(ram_used_pct, "ram_used_pct")
        cpu_pct = _require_float(cpu_used_pct, "cpu_used_pct")
        lat_ms = _require_float(latency_ms, "latency_ms")
        retry_ms = _require_int(retry_after_ms, "retry_after_ms")
        is_limited = _require_bool(rate_limited, "rate_limited")

        total_rss = sum(sample.rss_bytes for sample in seats)
        rss_by_id = {sample.seat_id: sample.rss_bytes for sample in seats}

        reasons: list[str] = []
        if is_limited or retry_ms > 0:
            reasons.append("rate_limited_429")
        if ram_pct >= self.critical:
            reasons.append("ram_critical")
        elif ram_pct >= self.high:
            reasons.append("ram_high")
        elif ram_pct >= self.elevated:
            reasons.append("ram_elevated")
        if cpu_pct >= self.critical:
            reasons.append("cpu_critical")
        elif cpu_pct >= self.cpu_throttle_pct:
            reasons.append("cpu_pressure")
        if lat_ms >= self.latency_throttle_ms:
            reasons.append("latency_pressure")

        reclaim_ids: tuple[str, ...] = ()
        if is_limited or retry_ms > 0:
            watermark = "rate_limited"
            decision = "backoff"
            admitted = 0
            delay_ms = max(retry_ms, _BASE_RATE_LIMIT_DELAY_MS)
        elif ram_pct >= self.critical or cpu_pct >= self.critical:
            watermark = "critical"
            decision = "backoff"
            admitted = 0
            overshoot = max(ram_pct - self.critical, cpu_pct - self.critical, 0.0)
            delay_ms = _CRITICAL_BASE_DELAY_MS + round(overshoot * 100.0)
            reclaim_ids = select_reclaim_candidates(
                seats,
                reclaim_target_bytes=0,
                min_idle_seconds=self.min_idle_seconds,
            )
        elif ram_pct >= self.high:
            watermark = "high"
            decision = "throttle"
            span = max(self.critical - self.high, 1.0)
            fraction = min(max((ram_pct - self.high) / span, 0.0), 1.0)
            delay_ms = _HIGH_BASE_DELAY_MS + round(fraction * 400.0)
            admitted = req if req == 0 else max(1, req // 2)
            relief_target = int(total_rss * 0.25) if total_rss > 0 else 0
            reclaim_ids = select_reclaim_candidates(
                seats,
                reclaim_target_bytes=relief_target,
                min_idle_seconds=self.min_idle_seconds,
            )
        elif (
            ram_pct >= self.elevated
            or cpu_pct >= self.cpu_throttle_pct
            or lat_ms >= self.latency_throttle_ms
        ):
            watermark = "elevated"
            decision = "throttle"
            span = max(self.high - self.elevated, 1.0)
            ram_fraction = (
                min(max((ram_pct - self.elevated) / span, 0.0), 1.0)
                if ram_pct >= self.elevated
                else 0.0
            )
            delay_ms = _ELEVATED_BASE_DELAY_MS + round(ram_fraction * 200.0)
            admitted = req
            if ram_pct >= self.elevated:
                relief_target = int(total_rss * 0.15) if total_rss > 0 else 0
                reclaim_ids = select_reclaim_candidates(
                    seats,
                    reclaim_target_bytes=relief_target,
                    min_idle_seconds=self.min_idle_seconds,
                )
        else:
            watermark = "healthy"
            decision = "admit"
            admitted = req
            delay_ms = 0

        reclaimable_bytes = sum(rss_by_id.get(sid, 0) for sid in reclaim_ids)
        result = SeatGovernorDecision(
            watermark_level=watermark,
            decision=decision,
            requested_seats=req,
            admitted_seats=admitted,
            recommended_delay_ms=delay_ms,
            reclaim_seat_ids=reclaim_ids,
            reclaimable_bytes=reclaimable_bytes,
            ram_used_pct=ram_pct,
            cpu_used_pct=cpu_pct,
            latency_ms=lat_ms,
            retry_after_ms=retry_ms,
            rate_limited=is_limited,
            total_rss_bytes=total_rss,
            pressure_reasons=tuple(reasons),
            has_invented_cap=False,
        )

        if self._state_path is not None:
            _atomic_write_json(self._state_path, result.to_dict())

        return result
