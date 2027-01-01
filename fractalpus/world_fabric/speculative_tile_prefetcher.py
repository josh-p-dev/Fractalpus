"""Speculative dirty-tile prefetcher with dynamic host-pressure backpressure.

Pure Python 3.10+ stdlib read-only perception/indexing helper (Canon Law 1).
Predicts adjacent and motion-aligned tiles around newly dirty tiles for any
number of concurrent seats, scaling speculative breadth dynamically from live
RAM/CPU pressure signals with zero invented concurrency caps.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

_CARDINAL_OFFSETS: tuple[tuple[int, int], ...] = (
    (-1, 0),
    (1, 0),
    (0, -1),
    (0, 1),
)
_DIAGONAL_OFFSETS: tuple[tuple[int, int], ...] = (
    (-1, -1),
    (-1, 1),
    (1, -1),
    (1, 1),
)

_PRIORITY_MOTION_VECTOR = 1.0
_PRIORITY_ADJACENT_4 = 0.7
_PRIORITY_ADJACENT_8 = 0.4


class PressureLevel(str, Enum):
    """Dynamic host-pressure tier governing speculative prefetch breadth."""

    NORMAL = "normal"
    ELEVATED = "elevated"
    CRITICAL = "critical"


@dataclass(frozen=True)
class PressureSnapshot:
    """Point-in-time host RAM/CPU pressure observation."""

    ram_used_ratio: float | None
    cpu_used_ratio: float | None
    source: str
    degraded: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this snapshot."""
        return {
            "ram_used_ratio": self.ram_used_ratio,
            "cpu_used_ratio": self.cpu_used_ratio,
            "source": self.source,
            "degraded": self.degraded,
        }


@dataclass(frozen=True)
class PrefetchHint:
    """Read-only speculative prefetch hint for a single tile coordinate."""

    seat_id: str
    tile_col: int
    tile_row: int
    grid_cols: int
    grid_rows: int
    priority: float
    reason: str
    frame_version: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this prefetch hint."""
        return {
            "seat_id": self.seat_id,
            "tile_col": self.tile_col,
            "tile_row": self.tile_row,
            "grid_cols": self.grid_cols,
            "grid_rows": self.grid_rows,
            "priority": self.priority,
            "reason": self.reason,
            "frame_version": self.frame_version,
        }


@dataclass(frozen=True)
class PrefetchScheduleResult:
    """Outcome of recording dirty tiles and scheduling speculative hints."""

    seat_id: str
    frame_version: int
    pressure_level: str
    pressure: PressureSnapshot
    scheduled: tuple[PrefetchHint, ...]
    suppressed_count: int
    throttled: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of this scheduling pass."""
        return {
            "seat_id": self.seat_id,
            "frame_version": self.frame_version,
            "pressure_level": self.pressure_level,
            "pressure": self.pressure.to_dict(),
            "scheduled": [hint.to_dict() for hint in self.scheduled],
            "suppressed_count": self.suppressed_count,
            "throttled": self.throttled,
        }


def _clamp_ratio(value: float | None) -> float | None:
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if numeric < 0.0:
        return 0.0
    if numeric > 1.0:
        return 1.0
    return numeric


def _probe_windows_ram_ratio() -> float | None:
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
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    ok = windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    if not ok:
        return None
    if status.ullTotalPhys > 0:
        used = status.ullTotalPhys - status.ullAvailPhys
        return _clamp_ratio(used / status.ullTotalPhys)
    return _clamp_ratio(status.dwMemoryLoad / 100.0)


def _probe_proc_meminfo_ratio() -> float | None:
    mem_total: int | None = None
    mem_available: int | None = None
    with open("/proc/meminfo", encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2:
                    mem_total = int(parts[1])
            elif line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2:
                    mem_available = int(parts[1])
            if mem_total is not None and mem_available is not None:
                break
    if mem_total is None or mem_total <= 0 or mem_available is None:
        return None
    return _clamp_ratio((mem_total - mem_available) / mem_total)


def _probe_loadavg_cpu_ratio() -> float | None:
    if not hasattr(os, "getloadavg"):
        return None
    load_1m = os.getloadavg()[0]
    cpu_count = os.cpu_count() or 1
    return _clamp_ratio(load_1m / float(max(1, cpu_count)))


def default_host_pressure_probe() -> PressureSnapshot:
    """Read live host RAM/CPU pressure using stdlib signals (strictly fail-open).

    Uses ``psutil`` only if it is already importable in the environment; otherwise
    falls back to Windows ``GlobalMemoryStatusEx`` via ``ctypes`` or Linux
    ``/proc/meminfo`` + ``os.getloadavg()``. Never raises.
    """
    ram_ratio: float | None = None
    cpu_ratio: float | None = None

    try:
        import psutil  # type: ignore[import-not-found]
    except ImportError:
        psutil = None

    if psutil is not None:
        try:
            ram_ratio = _clamp_ratio(psutil.virtual_memory().percent / 100.0)
        except (OSError, RuntimeError, AttributeError, TypeError, ValueError):
            ram_ratio = None
        try:
            cpu_ratio = _clamp_ratio(psutil.cpu_percent(interval=None) / 100.0)
        except (OSError, RuntimeError, AttributeError, TypeError, ValueError):
            cpu_ratio = None

    if ram_ratio is None:
        try:
            if sys.platform == "win32":
                ram_ratio = _probe_windows_ram_ratio()
            elif os.path.exists("/proc/meminfo"):
                ram_ratio = _probe_proc_meminfo_ratio()
        except (OSError, RuntimeError, AttributeError, TypeError, ValueError):
            ram_ratio = None

    if cpu_ratio is None:
        try:
            cpu_ratio = _probe_loadavg_cpu_ratio()
        except (OSError, RuntimeError, AttributeError, TypeError, ValueError):
            cpu_ratio = None

    if ram_ratio is None and cpu_ratio is None:
        return PressureSnapshot(
            ram_used_ratio=None,
            cpu_used_ratio=None,
            source="unavailable",
            degraded=True,
        )

    return PressureSnapshot(
        ram_used_ratio=ram_ratio,
        cpu_used_ratio=cpu_ratio,
        source="host",
        degraded=False,
    )


def _validate_ratio(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number in [0.0, 1.0], got {value!r}")
    numeric = float(value)
    if not (0.0 <= numeric <= 1.0):
        raise ValueError(f"{name} must be in [0.0, 1.0], got {value!r}")
    return numeric


class SpeculativeTilePrefetcher:
    """Thread-safe speculative dirty-tile prefetcher with dynamic backpressure.

    No fixed concurrency or queue caps are imposed; prefetch breadth scales
    dynamically with live host RAM/CPU pressure:
    - ``normal``: motion-vector + 8-neighborhood (cardinal + diagonal).
    - ``elevated``: motion-vector + 4-neighborhood core adjacency.
    - ``critical``: pause speculative scheduling until pressure recovers.
    """

    def __init__(
        self,
        *,
        pressure_probe: Callable[[], PressureSnapshot] | None = None,
        elevated_ram_ratio: float = 0.75,
        critical_ram_ratio: float = 0.90,
        elevated_cpu_ratio: float = 0.80,
        critical_cpu_ratio: float = 0.92,
        prewarm_callback: Callable[[PrefetchHint], Any] | None = None,
    ) -> None:
        self._elevated_ram_ratio = _validate_ratio(
            "elevated_ram_ratio", elevated_ram_ratio
        )
        self._critical_ram_ratio = _validate_ratio(
            "critical_ram_ratio", critical_ram_ratio
        )
        if self._elevated_ram_ratio > self._critical_ram_ratio:
            raise ValueError(
                "elevated_ram_ratio must be <= critical_ram_ratio "
                f"({self._elevated_ram_ratio} > {self._critical_ram_ratio})"
            )
        self._elevated_cpu_ratio = _validate_ratio(
            "elevated_cpu_ratio", elevated_cpu_ratio
        )
        self._critical_cpu_ratio = _validate_ratio(
            "critical_cpu_ratio", critical_cpu_ratio
        )
        if self._elevated_cpu_ratio > self._critical_cpu_ratio:
            raise ValueError(
                "elevated_cpu_ratio must be <= critical_cpu_ratio "
                f"({self._elevated_cpu_ratio} > {self._critical_cpu_ratio})"
            )

        self._pressure_probe = (
            pressure_probe
            if pressure_probe is not None
            else default_host_pressure_probe
        )
        self._prewarm_callback = prewarm_callback
        self._lock = threading.RLock()

        # Per-seat motion history: seat_id -> last dirty tile centroid (col, row).
        self._last_centroids: dict[str, tuple[float, float]] = {}

        # Deduplicated pending hints: (seat_id, tile_col, tile_row) -> PrefetchHint.
        self._pending: dict[tuple[str, int, int], PrefetchHint] = {}

        # Telemetry counters.
        self._frames_recorded = 0
        self._hints_scheduled = 0
        self._hints_suppressed = 0
        self._hints_drained = 0
        self._throttle_events = 0
        self._recovery_events = 0
        self._probe_errors = 0
        self._last_pressure_level: str | None = None
        self._last_ram_used_ratio: float | None = None
        self._last_cpu_used_ratio: float | None = None

    def _sample_pressure(self) -> tuple[PressureSnapshot, bool]:
        try:
            raw = self._pressure_probe()
        except Exception as exc:  # noqa: BLE001 - fail-open around caller-supplied probe
            logging.getLogger(__name__).debug("pressure probe failed: %s", exc)
            return (
                PressureSnapshot(
                    ram_used_ratio=None,
                    cpu_used_ratio=None,
                    source="unavailable",
                    degraded=True,
                ),
                True,
            )
        if not isinstance(raw, PressureSnapshot):
            return (
                PressureSnapshot(
                    ram_used_ratio=None,
                    cpu_used_ratio=None,
                    source="unavailable",
                    degraded=True,
                ),
                True,
            )
        return (
            PressureSnapshot(
                ram_used_ratio=_clamp_ratio(raw.ram_used_ratio),
                cpu_used_ratio=_clamp_ratio(raw.cpu_used_ratio),
                source=raw.source,
                degraded=bool(raw.degraded),
            ),
            False,
        )

    def _classify_pressure(self, snapshot: PressureSnapshot) -> str:
        ram = snapshot.ram_used_ratio
        cpu = snapshot.cpu_used_ratio
        if (ram is not None and ram >= self._critical_ram_ratio) or (
            cpu is not None and cpu >= self._critical_cpu_ratio
        ):
            return PressureLevel.CRITICAL.value
        if (ram is not None and ram >= self._elevated_ram_ratio) or (
            cpu is not None and cpu >= self._elevated_cpu_ratio
        ):
            return PressureLevel.ELEVATED.value
        return PressureLevel.NORMAL.value

    def record_and_schedule(
        self,
        seat_id: str,
        dirty_tiles: Sequence[tuple[int, int]],
        *,
        grid_cols: int,
        grid_rows: int,
        frame_version: int = 0,
    ) -> PrefetchScheduleResult:
        """Record dirty tiles for ``seat_id`` and schedule speculative hints."""
        if not isinstance(seat_id, str) or not seat_id.strip():
            raise ValueError(f"seat_id must be a non-empty string, got {seat_id!r}")
        if isinstance(grid_cols, bool) or not isinstance(grid_cols, int) or grid_cols <= 0:
            raise ValueError(f"grid_cols must be a positive int, got {grid_cols!r}")
        if isinstance(grid_rows, bool) or not isinstance(grid_rows, int) or grid_rows <= 0:
            raise ValueError(f"grid_rows must be a positive int, got {grid_rows!r}")

        pressure, had_probe_error = self._sample_pressure()
        pressure_level = self._classify_pressure(pressure)

        dirty_set: set[tuple[int, int]] = set()
        for col, row in dirty_tiles:
            if 0 <= col < grid_cols and 0 <= row < grid_rows:
                dirty_set.add((int(col), int(row)))

        callback_hints: list[PrefetchHint] = []

        with self._lock:
            self._frames_recorded += 1
            if had_probe_error:
                self._probe_errors += 1

            prev_level = self._last_pressure_level
            self._last_pressure_level = pressure_level
            self._last_ram_used_ratio = pressure.ram_used_ratio
            self._last_cpu_used_ratio = pressure.cpu_used_ratio

            throttled = pressure_level != PressureLevel.NORMAL.value
            if throttled and (
                prev_level is None
                or prev_level == PressureLevel.NORMAL.value
                or (
                    prev_level == PressureLevel.ELEVATED.value
                    and pressure_level == PressureLevel.CRITICAL.value
                )
            ):
                self._throttle_events += 1
            elif (
                not throttled
                and prev_level in (
                    PressureLevel.ELEVATED.value,
                    PressureLevel.CRITICAL.value,
                )
            ):
                self._recovery_events += 1

            prev_centroid = self._last_centroids.get(seat_id)
            motion_delta: tuple[int, int] | None = None
            if dirty_set:
                mean_col = sum(c for c, _ in dirty_set) / len(dirty_set)
                mean_row = sum(r for _, r in dirty_set) / len(dirty_set)
                self._last_centroids[seat_id] = (mean_col, mean_row)
                if prev_centroid is not None:
                    dx = round(mean_col - prev_centroid[0])
                    dy = round(mean_row - prev_centroid[1])
                    if dx != 0 or dy != 0:
                        motion_delta = (dx, dy)

            # Build candidate map: (col, row) -> (priority, reason).
            candidates: dict[tuple[int, int], tuple[float, str]] = {}

            def _add_candidate(col: int, row: int, priority: float, reason: str) -> None:
                if not (0 <= col < grid_cols and 0 <= row < grid_rows):
                    return
                if (col, row) in dirty_set:
                    return
                existing = candidates.get((col, row))
                if existing is None or priority > existing[0]:
                    candidates[(col, row)] = (priority, reason)

            if motion_delta is not None:
                dx, dy = motion_delta
                for col, row in dirty_set:
                    _add_candidate(
                        col + dx,
                        row + dy,
                        _PRIORITY_MOTION_VECTOR,
                        "motion_vector",
                    )

            for col, row in dirty_set:
                for ox, oy in _CARDINAL_OFFSETS:
                    _add_candidate(
                        col + ox,
                        row + oy,
                        _PRIORITY_ADJACENT_4,
                        "adjacent_4",
                    )
                for ox, oy in _DIAGONAL_OFFSETS:
                    _add_candidate(
                        col + ox,
                        row + oy,
                        _PRIORITY_ADJACENT_8,
                        "adjacent_8",
                    )

            ordered_candidates = sorted(
                candidates.items(),
                key=lambda item: (-item[1][0], item[0][1], item[0][0]),
            )

            scheduled_list: list[PrefetchHint] = []
            suppressed_count = 0

            if pressure_level == PressureLevel.CRITICAL.value:
                suppressed_count = len(ordered_candidates)
            else:
                for (col, row), (priority, reason) in ordered_candidates:
                    if (
                        pressure_level == PressureLevel.ELEVATED.value
                        and reason == "adjacent_8"
                    ):
                        suppressed_count += 1
                        continue
                    hint = PrefetchHint(
                        seat_id=seat_id,
                        tile_col=col,
                        tile_row=row,
                        grid_cols=grid_cols,
                        grid_rows=grid_rows,
                        priority=priority,
                        reason=reason,
                        frame_version=frame_version,
                    )
                    scheduled_list.append(hint)
                    key = (seat_id, col, row)
                    prev_hint = self._pending.get(key)
                    if (
                        prev_hint is None
                        or hint.priority > prev_hint.priority
                        or (
                            hint.priority == prev_hint.priority
                            and hint.frame_version >= prev_hint.frame_version
                        )
                    ):
                        self._pending[key] = hint

            self._hints_scheduled += len(scheduled_list)
            self._hints_suppressed += suppressed_count
            callback_hints = list(scheduled_list)

        if self._prewarm_callback is not None:
            for hint in callback_hints:
                try:
                    self._prewarm_callback(hint)
                except Exception as exc:  # noqa: BLE001 - fail-open around caller callback
                    logging.getLogger(__name__).debug(
                        "prewarm callback failed for seat=%s (%d,%d): %s",
                        hint.seat_id,
                        hint.tile_col,
                        hint.tile_row,
                        exc,
                    )

        return PrefetchScheduleResult(
            seat_id=seat_id,
            frame_version=frame_version,
            pressure_level=pressure_level,
            pressure=pressure,
            scheduled=tuple(scheduled_list),
            suppressed_count=suppressed_count,
            throttled=throttled,
        )

    def _sorted_pending(self, seat_id: str | None = None) -> list[PrefetchHint]:
        items = (
            [h for h in self._pending.values() if h.seat_id == seat_id]
            if seat_id is not None
            else list(self._pending.values())
        )
        items.sort(
            key=lambda h: (
                -h.priority,
                h.frame_version,
                h.seat_id,
                h.tile_row,
                h.tile_col,
            )
        )
        return items

    def peek_hints(self, seat_id: str | None = None) -> list[PrefetchHint]:
        """Return pending prefetch hints ordered by priority without removing them."""
        with self._lock:
            return self._sorted_pending(seat_id=seat_id)

    def drain_hints(
        self,
        seat_id: str | None = None,
        limit: int | None = None,
    ) -> list[PrefetchHint]:
        """Remove and return pending prefetch hints ordered by priority."""
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise ValueError(f"limit must be a non-negative int or None, got {limit!r}")
        with self._lock:
            ordered = self._sorted_pending(seat_id=seat_id)
            selected = ordered if limit is None else ordered[:limit]
            for hint in selected:
                self._pending.pop((hint.seat_id, hint.tile_col, hint.tile_row), None)
            self._hints_drained += len(selected)
            return selected

    def clear_seat(self, seat_id: str) -> None:
        """Clear pending prefetch hints and motion history for ``seat_id``."""
        with self._lock:
            self._last_centroids.pop(seat_id, None)
            keys_to_remove = [k for k in self._pending if k[0] == seat_id]
            for key in keys_to_remove:
                self._pending.pop(key, None)

    def snapshot_metrics(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of prefetcher telemetry counters."""
        with self._lock:
            active_seats = len(
                {seat for seat in self._last_centroids}
                | {key[0] for key in self._pending}
            )
            return {
                "frames_recorded": self._frames_recorded,
                "hints_scheduled": self._hints_scheduled,
                "hints_suppressed": self._hints_suppressed,
                "hints_drained": self._hints_drained,
                "throttle_events": self._throttle_events,
                "recovery_events": self._recovery_events,
                "pending_hints": len(self._pending),
                "active_seats": active_seats,
                "last_pressure_level": self._last_pressure_level,
                "last_ram_used_ratio": self._last_ram_used_ratio,
                "last_cpu_used_ratio": self._last_cpu_used_ratio,
                "probe_errors": self._probe_errors,
            }
