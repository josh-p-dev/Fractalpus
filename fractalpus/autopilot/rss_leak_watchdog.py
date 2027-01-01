"""Cross-OS Adaptive Daemon RSS-Leak Watchdog (FR-2 / #9014).

Pure Python 3.10+ stdlib daemon RSS trend evaluator. All pressure and headroom
ratios scale proportionally with live host RAM; zero static memory ceilings or
invented concurrency limits are used.
"""

from __future__ import annotations

import ctypes
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCHEMA_VERSION = "1.0"
_VALID_ACTIONS = frozenset({"healthy", "observe", "rotate_daemon"})


def _parse_utc_datetime(value: datetime | str, *, name: str) -> datetime:
    """Parse a timezone-aware datetime or ISO-8601 string with explicit offset."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{name} must be timezone-aware")
        return value.astimezone(timezone.utc)
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a timezone-aware datetime or ISO-8601 string")
    raw = value.strip()
    if not raw:
        raise ValueError(f"{name} must not be blank")
    normalized = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_non_negative_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a non-negative integer (bool rejected)")
    if value < 0:
        raise ValueError(f"{name} must be >= 0")
    return value


def _require_positive_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a positive integer (bool rejected)")
    if value < 1:
        raise ValueError(f"{name} must be >= 1")
    return value


def _require_finite_float(
    value: Any, *, name: str, allow_negative: bool = False
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number (bool rejected)")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite")
    if not allow_negative and parsed < 0.0:
        raise ValueError(f"{name} must be >= 0")
    return parsed


def _require_bool(value: Any, *, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a boolean")
    return value


@dataclass(frozen=True)
class RSSSample:
    """Validated RSS memory observation for a daemon process."""

    observed_utc: str
    rss_bytes: int
    total_host_ram_bytes: int | None = None
    pid: int | None = None
    daemon_name: str = ""

    def __post_init__(self) -> None:
        observed_dt = _parse_utc_datetime(self.observed_utc, name="observed_utc")
        object.__setattr__(self, "observed_utc", _format_utc_iso(observed_dt))
        _require_non_negative_int(self.rss_bytes, name="rss_bytes")
        if self.total_host_ram_bytes is not None:
            _require_positive_int(
                self.total_host_ram_bytes, name="total_host_ram_bytes"
            )
        if self.pid is not None:
            _require_positive_int(self.pid, name="pid")
        if not isinstance(self.daemon_name, str):
            raise TypeError("daemon_name must be a string")

    def to_dict(self) -> dict[str, Any]:
        return {
            "observed_utc": self.observed_utc,
            "rss_bytes": self.rss_bytes,
            "total_host_ram_bytes": self.total_host_ram_bytes,
            "pid": self.pid,
            "daemon_name": self.daemon_name,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> RSSSample:
        """Strictly parse and validate an RSS sample mapping."""
        if not isinstance(raw, Mapping):
            raise TypeError("RSS sample payload must be a mapping")
        if "observed_utc" not in raw:
            raise ValueError("observed_utc is required")
        if "rss_bytes" not in raw:
            raise ValueError("rss_bytes is required")
        return cls(
            observed_utc=raw["observed_utc"],
            rss_bytes=raw["rss_bytes"],
            total_host_ram_bytes=raw.get("total_host_ram_bytes"),
            pid=raw.get("pid"),
            daemon_name=raw.get("daemon_name", ""),
        )


@dataclass(frozen=True)
class RSSWatchdogVerdict:
    """Proportional RSS-leak watchdog verdict."""

    leak_detected: bool
    action: str
    monotonic_streak: int
    slope_bytes_per_second: float
    host_ram_ratio: float
    headroom_ratio: float
    initial_host_ram_ratio: float
    host_ram_ratio_delta: float
    sample_count: int
    total_host_ram_bytes: int
    latest_rss_bytes: int
    reason: str
    schema_version: str = _SCHEMA_VERSION

    def __post_init__(self) -> None:
        _require_bool(self.leak_detected, name="leak_detected")
        if not isinstance(self.action, str) or self.action not in _VALID_ACTIONS:
            raise ValueError(f"action must be one of {sorted(_VALID_ACTIONS)}")
        _require_non_negative_int(self.monotonic_streak, name="monotonic_streak")
        _require_finite_float(
            self.slope_bytes_per_second,
            name="slope_bytes_per_second",
            allow_negative=True,
        )
        _require_finite_float(self.host_ram_ratio, name="host_ram_ratio")
        _require_finite_float(self.headroom_ratio, name="headroom_ratio")
        _require_finite_float(
            self.initial_host_ram_ratio, name="initial_host_ram_ratio"
        )
        _require_finite_float(
            self.host_ram_ratio_delta,
            name="host_ram_ratio_delta",
            allow_negative=True,
        )
        _require_non_negative_int(self.sample_count, name="sample_count")
        _require_positive_int(self.total_host_ram_bytes, name="total_host_ram_bytes")
        _require_non_negative_int(self.latest_rss_bytes, name="latest_rss_bytes")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("reason must be a non-blank string")
        if not isinstance(self.schema_version, str) or not self.schema_version.strip():
            raise ValueError("schema_version must be a non-blank string")

    def to_dict(self) -> dict[str, Any]:
        return {
            "leak_detected": self.leak_detected,
            "action": self.action,
            "monotonic_streak": self.monotonic_streak,
            "slope_bytes_per_second": self.slope_bytes_per_second,
            "host_ram_ratio": self.host_ram_ratio,
            "headroom_ratio": self.headroom_ratio,
            "initial_host_ram_ratio": self.initial_host_ram_ratio,
            "host_ram_ratio_delta": self.host_ram_ratio_delta,
            "sample_count": self.sample_count,
            "total_host_ram_bytes": self.total_host_ram_bytes,
            "latest_rss_bytes": self.latest_rss_bytes,
            "reason": self.reason,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> RSSWatchdogVerdict:
        """Strictly parse and validate an RSSWatchdogVerdict mapping."""
        if not isinstance(raw, Mapping):
            raise TypeError("RSSWatchdogVerdict payload must be a mapping")
        return cls(
            leak_detected=raw["leak_detected"],
            action=raw["action"],
            monotonic_streak=raw["monotonic_streak"],
            slope_bytes_per_second=raw["slope_bytes_per_second"],
            host_ram_ratio=raw["host_ram_ratio"],
            headroom_ratio=raw["headroom_ratio"],
            initial_host_ram_ratio=raw["initial_host_ram_ratio"],
            host_ram_ratio_delta=raw["host_ram_ratio_delta"],
            sample_count=raw["sample_count"],
            total_host_ram_bytes=raw["total_host_ram_bytes"],
            latest_rss_bytes=raw["latest_rss_bytes"],
            reason=raw["reason"],
            schema_version=raw.get("schema_version", _SCHEMA_VERSION),
        )


def detect_total_host_ram_bytes() -> int:
    """Detect total physical host RAM in bytes using pure stdlib probes."""
    if os.name == "nt":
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
                if total > 0:
                    return total
        except (AttributeError, OSError, ValueError):
            pass

    if hasattr(os, "sysconf"):
        try:
            page_size = os.sysconf("SC_PAGE_SIZE")
            phys_pages = os.sysconf("SC_PHYS_PAGES")
            total = int(page_size) * int(phys_pages)
            if total > 0:
                return total
        except (OSError, ValueError, TypeError):
            pass

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        total = int(parts[1]) * 1024
                        if total > 0:
                            return total
        except (OSError, ValueError):
            pass

    raise RuntimeError("Unable to detect total physical host RAM via stdlib probes")


def _normalize_sample(item: RSSSample | Mapping[str, Any]) -> tuple[RSSSample, datetime]:
    if isinstance(item, RSSSample):
        validated = RSSSample.from_mapping(item.to_dict())
    elif isinstance(item, Mapping):
        validated = RSSSample.from_mapping(item)
    else:
        raise TypeError("sample item must be an RSSSample or mapping")
    observed_dt = _parse_utc_datetime(validated.observed_utc, name="observed_utc")
    return validated, observed_dt


def _ols_slope_bytes_per_second(points: Sequence[tuple[RSSSample, datetime]]) -> float:
    """Compute ordinary least-squares slope of RSS bytes vs elapsed seconds."""
    if len(points) < 2:
        return 0.0
    t0 = points[0][1]
    xs = [(dt - t0).total_seconds() for _, dt in points]
    ys = [float(sample.rss_bytes) for sample, _ in points]
    n = float(len(points))
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 0.0:
        return 0.0
    numer = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    return numer / denom


def _tail_monotonic_streak(points: Sequence[tuple[RSSSample, datetime]]) -> int:
    """Count consecutive strictly increasing RSS intervals ending at latest sample."""
    streak = 0
    for idx in range(len(points) - 1, 0, -1):
        curr_rss = points[idx][0].rss_bytes
        prev_rss = points[idx - 1][0].rss_bytes
        if curr_rss > prev_rss:
            streak += 1
        else:
            break
    return streak


def evaluate_rss_leak_watchdog(
    samples: Sequence[RSSSample | Mapping[str, Any]],
    *,
    total_host_ram_bytes: int | None = None,
    min_monotonic_streak: int = 3,
    min_host_ram_ratio_delta: float = 0.02,
    min_host_ram_ratio_for_rotation: float = 0.10,
) -> RSSWatchdogVerdict:
    """Evaluate daemon RSS samples for sustained proportional memory growth."""
    streak_threshold = _require_positive_int(
        min_monotonic_streak, name="min_monotonic_streak"
    )
    delta_threshold = _require_finite_float(
        min_host_ram_ratio_delta, name="min_host_ram_ratio_delta"
    )
    ratio_threshold = _require_finite_float(
        min_host_ram_ratio_for_rotation, name="min_host_ram_ratio_for_rotation"
    )
    if total_host_ram_bytes is not None:
        resolved_ram: int | None = _require_positive_int(
            total_host_ram_bytes, name="total_host_ram_bytes"
        )
    else:
        resolved_ram = None

    if isinstance(samples, (str, bytes, bytearray, Mapping)) or not isinstance(
        samples, Sequence
    ):
        raise TypeError("samples must be a sequence of RSSSample or mapping items")

    normalized: list[tuple[RSSSample, datetime]] = [
        _normalize_sample(item) for item in samples
    ]
    normalized.sort(key=lambda pair: pair[1])

    if resolved_ram is None:
        for sample, _ in reversed(normalized):
            if sample.total_host_ram_bytes is not None:
                resolved_ram = sample.total_host_ram_bytes
                break
    if resolved_ram is None:
        resolved_ram = detect_total_host_ram_bytes()

    sample_count = len(normalized)
    if sample_count < 2:
        latest_rss = normalized[-1][0].rss_bytes if sample_count == 1 else 0
        ratio = latest_rss / resolved_ram
        headroom = max(0.0, 1.0 - ratio)
        return RSSWatchdogVerdict(
            leak_detected=False,
            action="observe",
            monotonic_streak=0,
            slope_bytes_per_second=0.0,
            host_ram_ratio=ratio,
            headroom_ratio=headroom,
            initial_host_ram_ratio=ratio,
            host_ram_ratio_delta=0.0,
            sample_count=sample_count,
            total_host_ram_bytes=resolved_ram,
            latest_rss_bytes=latest_rss,
            reason="insufficient_samples",
        )

    initial_rss = normalized[0][0].rss_bytes
    latest_rss = normalized[-1][0].rss_bytes
    initial_ratio = initial_rss / resolved_ram
    host_ram_ratio = latest_rss / resolved_ram
    headroom_ratio = max(0.0, 1.0 - host_ram_ratio)
    host_ram_ratio_delta = host_ram_ratio - initial_ratio
    monotonic_streak = _tail_monotonic_streak(normalized)
    slope = _ols_slope_bytes_per_second(normalized)

    if monotonic_streak >= streak_threshold and slope > 0.0:
        if (
            host_ram_ratio_delta >= delta_threshold
            and host_ram_ratio >= ratio_threshold
        ):
            return RSSWatchdogVerdict(
                leak_detected=True,
                action="rotate_daemon",
                monotonic_streak=monotonic_streak,
                slope_bytes_per_second=slope,
                host_ram_ratio=host_ram_ratio,
                headroom_ratio=headroom_ratio,
                initial_host_ram_ratio=initial_ratio,
                host_ram_ratio_delta=host_ram_ratio_delta,
                sample_count=sample_count,
                total_host_ram_bytes=resolved_ram,
                latest_rss_bytes=latest_rss,
                reason="sustained_monotonic_rss_growth",
            )
        return RSSWatchdogVerdict(
            leak_detected=False,
            action="observe",
            monotonic_streak=monotonic_streak,
            slope_bytes_per_second=slope,
            host_ram_ratio=host_ram_ratio,
            headroom_ratio=headroom_ratio,
            initial_host_ram_ratio=initial_ratio,
            host_ram_ratio_delta=host_ram_ratio_delta,
            sample_count=sample_count,
            total_host_ram_bytes=resolved_ram,
            latest_rss_bytes=latest_rss,
            reason="monotonic_growth_within_headroom",
        )

    return RSSWatchdogVerdict(
        leak_detected=False,
        action="healthy",
        monotonic_streak=monotonic_streak,
        slope_bytes_per_second=slope,
        host_ram_ratio=host_ram_ratio,
        headroom_ratio=headroom_ratio,
        initial_host_ram_ratio=initial_ratio,
        host_ram_ratio_delta=host_ram_ratio_delta,
        sample_count=sample_count,
        total_host_ram_bytes=resolved_ram,
        latest_rss_bytes=latest_rss,
        reason="bounded_or_sawtooth_rss",
    )


__all__ = [
    "RSSSample",
    "RSSWatchdogVerdict",
    "detect_total_host_ram_bytes",
    "evaluate_rss_leak_watchdog",
]
