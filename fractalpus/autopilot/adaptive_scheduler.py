"""Adaptive event-driven scheduler & <2% idle CPU budget guard (Issue #4780).

Provides:
- Adaptive idle backoff (default ``2.0s -> 5.0s -> 15.0s``) with optional
  bounded relative jitter.
- True OS/threading event-driven sleep via ``threading.Event`` for sub-50ms
  immediate wake on IPC/notify, optional lightweight filesystem-change watch
  hook, optional signal wake helper, and clean cooperative shutdown.
- Live stdlib-only process RSS & rolling CPU% self-throttling guard that
  dynamically stretches sleep intervals when pressure exceeds budget (zero
  invented worker/slot caps).
"""

from __future__ import annotations

import ctypes
import math
import os
import random
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, Self

# Legacy win_hdesk_studio_bridge removed in ghost_hands 8-module core reset.
MultiSeatTelemetrySnapshot = Any
from fractalpus.hardware.cross_repo_headroom_broker import (
    CrossRepoHeadroomBroker,
    HeadroomArbitration,
)

DEFAULT_BACKOFF_SCHEDULE: tuple[float, ...] = (2.0, 5.0, 15.0)
IDLE_BACKOFF_SCHEDULE: tuple[float, ...] = (0.25, 5.0, 30.0, 60.0)
GAME_PAUSE_INTERVAL_SECONDS: float = 60.0
MAX_JITTER_RATIO: float = 0.5

# Win32 SHQueryUserNotificationState return values
QUNS_BUSY: int = 2
QUNS_RUNNING_D3D_FULL_SCREEN: int = 3
QUNS_PRESENTATION_MODE: int = 4
_GAME_ACTIVE_QUNS_STATES: frozenset[int] = frozenset(
    {QUNS_BUSY, QUNS_RUNNING_D3D_FULL_SCREEN, QUNS_PRESENTATION_MODE}
)


def is_fullscreen_or_game_active(
    *,
    platform: str | None = None,
    sh_query_fn: Callable[[], int | None] | None = None,
) -> bool:
    """Detect fullscreen D3D / gaming / busy user notification state (zero subprocesses).

    Uses Win32 ``shell32.SHQueryUserNotificationState`` via stdlib ``ctypes``.
    Safe fail-open fallback returning ``False`` on non-Windows or errors.
    """
    if sh_query_fn is not None:
        try:
            state = sh_query_fn()
            return state is not None and int(state) in _GAME_ACTIVE_QUNS_STATES
        except (OSError, ValueError, TypeError):
            return False

    if (platform or sys.platform) != "win32":
        return False

    try:
        shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
        state_val = ctypes.c_int(0)
        hr = int(shell32.SHQueryUserNotificationState(ctypes.byref(state_val)))
        if hr != 0:
            return False
        return int(state_val.value) in _GAME_ACTIVE_QUNS_STATES
    except (OSError, ValueError, AttributeError, ctypes.ArgumentError, TypeError):
        return False


def compute_idle_backoff_interval(
    active_count: int,
    idle_streak: int,
    *,
    base_interval: float = 0.25,
    schedule: Sequence[float] = IDLE_BACKOFF_SCHEDULE,
    game_active: bool = False,
    game_pause_interval: float = GAME_PAUSE_INTERVAL_SECONDS,
) -> float:
    """Compute the adaptive sleep interval for active, idle, or gaming states.

    - When ``game_active`` is True: clamp to at least ``max(game_pause_interval, schedule[-1])``.
    - When ``active_count > 0``: return ``base_interval``.
    - When ``active_count <= 0``: ramp progressively along ``schedule``
      (default ``0.25s -> 5.0s -> 30.0s -> 60.0s``, capped at ``60.0s``).
    """
    resolved_schedule = tuple(float(v) for v in schedule) if schedule else IDLE_BACKOFF_SCHEDULE
    if game_active:
        return max(float(game_pause_interval), resolved_schedule[-1])
    if active_count > 0:
        return max(0.05, float(base_interval))
    idx = min(max(0, int(idle_streak)), len(resolved_schedule) - 1)
    return resolved_schedule[idx]


def _is_finite_real(value: Any) -> bool:
    """Return True for finite ``int``/``float`` values, strictly rejecting ``bool``."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def get_process_rss_mb(pid: int | None = None) -> float | None:
    """Measure live resident set size (RSS) in MiB using stdlib only.

    Returns ``None`` if the OS does not expose RSS information for ``pid``.
    """
    if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int)):
        return None
    target_pid = pid if pid is not None else os.getpid()
    if target_pid <= 0:
        return None

    if os.name == "nt":
        return _get_windows_rss_mb(target_pid)

    return _get_posix_rss_mb(target_pid)


def _get_windows_rss_mb(pid: int) -> float | None:
    """Query Win32 ``GetProcessMemoryInfo`` WorkingSetSize via ``ctypes``."""
    try:
        class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        psapi = ctypes.windll.psapi  # type: ignore[attr-defined]

        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_ulong,
        ]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int

        process_query_limited = 0x1000
        process_vm_read = 0x0010
        handle = None
        if pid == os.getpid():
            handle = kernel32.GetCurrentProcess()
            close_handle = False
        else:
            handle = kernel32.OpenProcess(process_query_limited | process_vm_read, False, pid)
            close_handle = True

        if not handle:
            return None

        try:
            counters = _PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return None
            return round(float(counters.WorkingSetSize) / (1024.0 * 1024.0), 3)
        finally:
            if close_handle:
                kernel32.CloseHandle(handle)
    except (OSError, ValueError, AttributeError, ctypes.ArgumentError):
        return None


def _get_posix_rss_mb(pid: int) -> float | None:
    """Query POSIX RSS from ``/proc/<pid>/statm`` or ``resource.getrusage``."""
    statm_path = Path(f"/proc/{pid}/statm")
    if statm_path.is_file():
        try:
            parts = statm_path.read_text(encoding="ascii").strip().split()
            if len(parts) >= 2:
                rss_pages = int(parts[1])
                page_size = os.sysconf("SC_PAGE_SIZE")
                return round(float(rss_pages * page_size) / (1024.0 * 1024.0), 3)
        except (OSError, ValueError):
            pass

    if pid == os.getpid():
        try:
            import resource

            ru_maxrss = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
            # macOS reports bytes; Linux reports KiB.
            divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
            return round(ru_maxrss / divisor, 3)
        except (ImportError, OSError, ValueError):
            return None

    return None


@dataclass(frozen=True)
class AdaptiveSchedulerConfig:
    """Configuration for :class:`AdaptiveScheduler`."""

    backoff_schedule: tuple[float, ...] = DEFAULT_BACKOFF_SCHEDULE
    jitter_ratio: float = 0.0
    cpu_budget_pct: float = 2.0
    rss_soft_limit_mb: float | None = 512.0
    max_throttle_factor: float = 4.0
    watch_paths: tuple[Path, ...] = field(default_factory=tuple)
    watch_poll_interval: float = 0.05

    def __post_init__(self) -> None:
        if isinstance(self.backoff_schedule, (str, bytes)):
            raise ValueError("backoff_schedule must be a sequence of positive finite floats")  # noqa: TRY004
        raw_schedule = tuple(self.backoff_schedule)
        if not raw_schedule or any(not _is_finite_real(v) or float(v) <= 0.0 for v in raw_schedule):
            raise ValueError("backoff_schedule must be a non-empty sequence of positive finite floats")
        schedule = tuple(float(v) for v in raw_schedule)
        object.__setattr__(self, "backoff_schedule", schedule)

        if not _is_finite_real(self.jitter_ratio):
            raise ValueError("jitter_ratio must be a finite float")
        raw_jitter = float(self.jitter_ratio)
        clamped_jitter = min(max(raw_jitter, 0.0), MAX_JITTER_RATIO)
        object.__setattr__(self, "jitter_ratio", clamped_jitter)

        if not _is_finite_real(self.cpu_budget_pct) or float(self.cpu_budget_pct) <= 0.0:
            raise ValueError("cpu_budget_pct must be a finite float > 0.0")
        object.__setattr__(self, "cpu_budget_pct", float(self.cpu_budget_pct))

        if self.rss_soft_limit_mb is not None:
            if not _is_finite_real(self.rss_soft_limit_mb) or float(self.rss_soft_limit_mb) <= 0.0:
                raise ValueError("rss_soft_limit_mb must be a finite float > 0.0 or None")
            object.__setattr__(self, "rss_soft_limit_mb", float(self.rss_soft_limit_mb))

        if not _is_finite_real(self.max_throttle_factor) or float(self.max_throttle_factor) < 1.0:
            raise ValueError("max_throttle_factor must be a finite float >= 1.0")
        object.__setattr__(self, "max_throttle_factor", float(self.max_throttle_factor))

        if not _is_finite_real(self.watch_poll_interval) or float(self.watch_poll_interval) <= 0.0:
            raise ValueError("watch_poll_interval must be a finite float > 0.0")
        object.__setattr__(self, "watch_poll_interval", float(self.watch_poll_interval))

        normalized_paths = tuple(Path(p) for p in self.watch_paths)
        object.__setattr__(self, "watch_paths", normalized_paths)


@dataclass(frozen=True)
class DesktopRebalanceDecision:
    """Adaptive rebalancing decision derived from live HDESK/WGC/WASAPI telemetry."""

    active_seats: int
    human_priority_yielding: bool
    backpressure_level: str
    pacing_multiplier: float
    recommended_wgc_fps_scale: float
    defer_background_seats: bool
    reason: str


@dataclass(frozen=True)
class WakeEvent:
    """Outcome returned by :meth:`AdaptiveScheduler.wait`."""

    reason: str
    woken: bool
    stopped: bool
    slept_seconds: float
    interval_seconds: float
    changed_paths: tuple[str, ...] = ()


def _stat_signature(path: Path) -> tuple[bool, int | None, int | None]:
    """Return a lightweight ``(exists, mtime_ns, size)`` signature for ``path``."""
    try:
        st = path.stat()
    except OSError:
        return (False, None, None)
    return (True, int(st.st_mtime_ns), int(st.st_size))


class AdaptiveScheduler:
    """Event-driven idle scheduler with adaptive backoff and CPU/RSS self-throttle."""

    def __init__(
        self,
        config: AdaptiveSchedulerConfig | None = None,
        *,
        backoff_schedule: Sequence[float] | None = None,
        jitter_ratio: float | None = None,
        cpu_budget_pct: float | None = None,
        rss_soft_limit_mb: float | None = None,
        max_throttle_factor: float | None = None,
        watch_paths: Sequence[Path | str] | None = None,
        watch_poll_interval: float | None = None,
        wall_clock: Callable[[], float] = time.monotonic,
        cpu_clock: Callable[[], float] = time.process_time,
        rss_sampler: Callable[[], float | None] = get_process_rss_mb,
        rng: random.Random | None = None,
        headroom_broker: CrossRepoHeadroomBroker | None = None,
        repo_id: str | None = None,
        desktop_telemetry_sampler: Callable[[], MultiSeatTelemetrySnapshot | None] | None = None,
        game_state_probe: Callable[[], bool] | None = None,
        game_pause_interval: float = GAME_PAUSE_INTERVAL_SECONDS,
    ) -> None:
        base = config or AdaptiveSchedulerConfig()
        self.config = AdaptiveSchedulerConfig(
            backoff_schedule=(
                tuple(float(v) for v in backoff_schedule)
                if backoff_schedule is not None
                else base.backoff_schedule
            ),
            jitter_ratio=base.jitter_ratio if jitter_ratio is None else jitter_ratio,
            cpu_budget_pct=base.cpu_budget_pct if cpu_budget_pct is None else cpu_budget_pct,
            rss_soft_limit_mb=(
                base.rss_soft_limit_mb if rss_soft_limit_mb is None else rss_soft_limit_mb
            ),
            max_throttle_factor=(
                base.max_throttle_factor if max_throttle_factor is None else max_throttle_factor
            ),
            watch_paths=(
                tuple(Path(p) for p in watch_paths)
                if watch_paths is not None
                else base.watch_paths
            ),
            watch_poll_interval=(
                base.watch_poll_interval if watch_poll_interval is None else watch_poll_interval
            ),
        )

        self._wall_clock = wall_clock
        self._cpu_clock = cpu_clock
        self._rss_sampler = rss_sampler
        self._rng = rng if rng is not None else random.Random()
        self._headroom_broker = headroom_broker
        self._repo_id = repo_id or str(Path.cwd())
        self._last_headroom: HeadroomArbitration | None = None
        self._desktop_telemetry_sampler = desktop_telemetry_sampler
        self._last_desktop_decision: DesktopRebalanceDecision | None = None
        self._game_state_probe = game_state_probe
        self._game_pause_interval = (
            float(game_pause_interval)
            if _is_finite_real(game_pause_interval) and float(game_pause_interval) > 0.0
            else GAME_PAUSE_INTERVAL_SECONDS
        )
        self._game_pause_active: bool = False

        self._lock = threading.Lock()
        self._wake_event = threading.Event()
        self._stopped = False
        self._idle_streak = 0
        self._wake_count = 0
        self._last_wake_reason: str | None = None
        self._pending_reason: str | None = None

        self._watch_paths: list[Path] = list(self.config.watch_paths)
        self._watch_baseline: dict[str, tuple[bool, int | None, int | None]] = {
            str(p): _stat_signature(p) for p in self._watch_paths
        }

        self._last_wall = self._wall_clock()
        self._last_cpu = self._cpu_clock()
        self._cpu_pct: float = 0.0
        self._rss_mb: float | None = None
        self._throttle_factor: float = 1.0
        self._throttled: bool = False
        self._installed_signals: dict[int, Any] = {}

    @property
    def current_interval(self) -> float:
        """Current unthrottled backoff interval in seconds."""
        with self._lock:
            return self._compute_base_interval_locked()

    @property
    def idle_streak(self) -> int:
        with self._lock:
            return self._idle_streak

    @property
    def wake_count(self) -> int:
        with self._lock:
            return self._wake_count

    @property
    def last_wake_reason(self) -> str | None:
        with self._lock:
            return self._last_wake_reason

    @property
    def is_stopped(self) -> bool:
        with self._lock:
            return self._stopped

    @property
    def is_game_pause_active(self) -> bool:
        with self._lock:
            return self._game_pause_active

    def _probe_game_active(self) -> bool:
        if self._game_state_probe is None:
            return False
        try:
            return bool(self._game_state_probe())
        except (OSError, ValueError, RuntimeError, TypeError):
            return False

    def _compute_base_interval_locked(self) -> float:
        schedule = self.config.backoff_schedule
        if self._idle_streak <= 0:
            return schedule[0]
        idx = min(self._idle_streak, len(schedule) - 1)
        return schedule[idx]

    def _apply_jitter(self, interval: float) -> float:
        ratio = self.config.jitter_ratio
        if ratio <= 0.0:
            return interval
        factor = 1.0 + self._rng.uniform(-ratio, ratio)
        return max(0.0, interval * factor)

    def compute_desktop_rebalance(
        self,
        snapshot: MultiSeatTelemetrySnapshot,
    ) -> DesktopRebalanceDecision:
        """Compute a headroom-driven rebalance decision from multi-seat telemetry."""
        if snapshot.human_desktop_priority_active:
            pacing = min(self.config.max_throttle_factor, max(2.0, self.config.max_throttle_factor))
            return DesktopRebalanceDecision(
                active_seats=snapshot.active_seats,
                human_priority_yielding=True,
                backpressure_level="human_yield",
                pacing_multiplier=round(max(1.0, pacing), 4),
                recommended_wgc_fps_scale=0.25,
                defer_background_seats=True,
                reason=f"human_desktop_priority_active (takeovers={snapshot.human_takeover_count})",
            )

        pressure = 0.0
        reasons: list[str] = []

        if snapshot.total_dropped_frames > 0:
            pressure += min(1.5, 0.25 + 0.05 * snapshot.total_dropped_frames)
            reasons.append(f"dropped_frames={snapshot.total_dropped_frames}")

        if snapshot.avg_dirty_tile_ratio > 0.5:
            pressure += (snapshot.avg_dirty_tile_ratio - 0.5) * 1.5
            reasons.append(f"dirty_tile_ratio={snapshot.avg_dirty_tile_ratio:.2f}")

        limit_mb = self.config.rss_soft_limit_mb
        over_cpu = self._cpu_pct > self.config.cpu_budget_pct
        over_rss = limit_mb is not None and self._rss_mb is not None and self._rss_mb > limit_mb
        if snapshot.active_wasapi_streams > 0 and (over_cpu or over_rss or pressure > 0.0):
            pressure += 0.15 * min(snapshot.active_wasapi_streams, 8)
            reasons.append(f"active_wasapi_streams={snapshot.active_wasapi_streams}")

        if pressure <= 0.0:
            return DesktopRebalanceDecision(
                active_seats=snapshot.active_seats,
                human_priority_yielding=False,
                backpressure_level="nominal",
                pacing_multiplier=1.0,
                recommended_wgc_fps_scale=1.0,
                defer_background_seats=False,
                reason="nominal",
            )

        pacing_multiplier = round(min(self.config.max_throttle_factor, 1.0 + pressure), 4)
        recommended_wgc_fps_scale = round(max(0.2, min(1.0, 1.0 / pacing_multiplier)), 4)
        backpressure_level = "high" if pacing_multiplier >= 2.0 else "elevated"
        defer_background_seats = backpressure_level == "high"
        return DesktopRebalanceDecision(
            active_seats=snapshot.active_seats,
            human_priority_yielding=False,
            backpressure_level=backpressure_level,
            pacing_multiplier=pacing_multiplier,
            recommended_wgc_fps_scale=recommended_wgc_fps_scale,
            defer_background_seats=defer_background_seats,
            reason="; ".join(reasons),
        )

    def ingest_desktop_telemetry(
        self,
        snapshot: MultiSeatTelemetrySnapshot,
    ) -> DesktopRebalanceDecision:
        """Thread-safely ingest live multi-seat telemetry and update throttle state."""
        with self._lock:
            decision = self.compute_desktop_rebalance(snapshot)
            self._last_desktop_decision = decision
            if decision.pacing_multiplier > 1.0:
                self._throttle_factor = min(
                    max(self._throttle_factor, decision.pacing_multiplier),
                    self.config.max_throttle_factor,
                )
                self._throttled = True
            else:
                limit_mb = self.config.rss_soft_limit_mb
                over_cpu = self._cpu_pct > self.config.cpu_budget_pct
                over_rss = (
                    limit_mb is not None
                    and self._rss_mb is not None
                    and self._rss_mb > limit_mb
                )
                headroom_throttling = (
                    self._last_headroom is not None
                    and self._last_headroom.pacing_multiplier > 1.0
                )
                if not over_cpu and not over_rss and not headroom_throttling:
                    self._throttle_factor = 1.0
                    self._throttled = False
            return decision

    def _sample_resources_locked(self) -> tuple[float, float | None, bool, float]:
        now_wall = self._wall_clock()
        now_cpu = self._cpu_clock()
        wall_delta = now_wall - self._last_wall
        cpu_delta = now_cpu - self._last_cpu

        if math.isfinite(wall_delta) and math.isfinite(cpu_delta) and wall_delta > 0.0:
            cpu_pct = (cpu_delta / wall_delta) * 100.0
            self._cpu_pct = max(0.0, cpu_pct) if math.isfinite(cpu_pct) else 0.0
            self._last_wall = now_wall
            self._last_cpu = now_cpu

        raw_rss = self._rss_sampler()
        if raw_rss is not None and (not _is_finite_real(raw_rss) or float(raw_rss) < 0.0):
            self._rss_mb = None
        else:
            self._rss_mb = float(raw_rss) if raw_rss is not None else None

        factor = 1.0
        if self._cpu_pct > self.config.cpu_budget_pct:
            cpu_ratio = self._cpu_pct / self.config.cpu_budget_pct
            factor = max(factor, cpu_ratio)

        limit_mb = self.config.rss_soft_limit_mb
        if limit_mb is not None and self._rss_mb is not None and self._rss_mb > limit_mb:
            rss_ratio = self._rss_mb / limit_mb
            factor = max(factor, rss_ratio)

        if self._headroom_broker is not None:
            arb = self._headroom_broker.arbitrate(
                self._repo_id,
                process_rss_mb=self._rss_mb,
                process_cpu_pct=self._cpu_pct,
            )
            self._last_headroom = arb
            factor = max(factor, arb.pacing_multiplier)

        if self._desktop_telemetry_sampler is not None:
            snap = self._desktop_telemetry_sampler()
            if snap is not None:
                decision = self.compute_desktop_rebalance(snap)
                self._last_desktop_decision = decision
                factor = max(factor, decision.pacing_multiplier)

        if factor > 1.0:
            self._throttle_factor = min(factor, self.config.max_throttle_factor)
            self._throttled = True
        else:
            self._throttle_factor = 1.0
            self._throttled = False

        return self._cpu_pct, self._rss_mb, self._throttled, self._throttle_factor

    def sample_resources(self) -> dict[str, Any]:
        """Refresh rolling CPU% and RSS telemetry and update throttle state."""
        with self._lock:
            cpu_pct, rss_mb, throttled, throttle_factor = self._sample_resources_locked()
            base_interval = self._compute_base_interval_locked()
            last_headroom = self._last_headroom
            last_desktop = self._last_desktop_decision
            return {
                "cpu_pct": round(cpu_pct, 4),
                "rss_mb": rss_mb,
                "throttled": throttled,
                "throttle_factor": round(throttle_factor, 4),
                "effective_interval": round(base_interval * throttle_factor, 6),
                "cross_repo_pressure_level": (
                    last_headroom.pressure_level if last_headroom is not None else None
                ),
                "cross_repo_active_tenants": (
                    last_headroom.active_tenants if last_headroom is not None else None
                ),
                "cross_repo_pacing_multiplier": (
                    last_headroom.pacing_multiplier if last_headroom is not None else None
                ),
                "desktop_active_seats": (
                    last_desktop.active_seats if last_desktop is not None else 0
                ),
                "desktop_human_priority_yielding": (
                    last_desktop.human_priority_yielding if last_desktop is not None else False
                ),
                "desktop_backpressure_level": (
                    last_desktop.backpressure_level if last_desktop is not None else "nominal"
                ),
                "desktop_pacing_multiplier": (
                    last_desktop.pacing_multiplier if last_desktop is not None else 1.0
                ),
                "desktop_recommended_wgc_fps_scale": (
                    last_desktop.recommended_wgc_fps_scale if last_desktop is not None else 1.0
                ),
                "game_pause_active": self._game_pause_active,
            }

    def record_activity(self) -> float:
        """Reset idle backoff to the base interval after productive work."""
        with self._lock:
            self._idle_streak = 0
            return self._compute_base_interval_locked()

    def on_work(self) -> float:
        """Alias for :meth:`record_activity`."""
        return self.record_activity()

    def record_idle(self) -> float:
        """Advance idle streak one step along the backoff schedule."""
        with self._lock:
            self._idle_streak += 1
            return self._compute_base_interval_locked()

    def record_tick(self, *, had_work: bool) -> float:
        """Update backoff state based on whether the last tick had work."""
        return self.record_activity() if had_work else self.record_idle()

    def step(self, *, had_work: bool) -> float:
        """Alias for :meth:`record_tick`."""
        return self.record_tick(had_work=had_work)

    def notify(self, reason: str = "ipc") -> None:
        """Immediately wake a sleeping :meth:`wait` call."""
        with self._lock:
            self._pending_reason = reason
            self._last_wake_reason = reason
            self._wake_count += 1
        self._wake_event.set()

    def wake(self, reason: str = "wake") -> None:
        """Alias for :meth:`notify` with default reason ``'wake'``."""
        self.notify(reason=reason)

    def stop(self, reason: str = "stop") -> None:
        """Cooperatively stop the scheduler and wake any blocked :meth:`wait`."""
        with self._lock:
            self._stopped = True
            self._pending_reason = reason
            self._last_wake_reason = reason
            self._wake_count += 1
        self._wake_event.set()

    def close(self) -> None:
        """Stop the scheduler and restore any installed signal handlers."""
        self.stop(reason="close")
        self.restore_signal_handlers()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def register_watch_path(self, path: Path | str) -> Path:
        """Add ``path`` to the lightweight filesystem-change watch set."""
        p = Path(path)
        key = str(p)
        with self._lock:
            if p not in self._watch_paths:
                self._watch_paths.append(p)
            self._watch_baseline[key] = _stat_signature(p)
        return p

    def unregister_watch_path(self, path: Path | str) -> bool:
        """Remove ``path`` from the filesystem-change watch set."""
        p = Path(path)
        key = str(p)
        with self._lock:
            try:
                self._watch_paths.remove(p)
            except ValueError:
                return False
            self._watch_baseline.pop(key, None)
            return True

    def _check_watch_paths(self) -> tuple[str, ...]:
        with self._lock:
            paths = list(self._watch_paths)
            baseline = dict(self._watch_baseline)

        if not paths:
            return ()

        changed: list[str] = []
        updates: dict[str, tuple[bool, int | None, int | None]] = {}
        for path in paths:
            key = str(path)
            sig = _stat_signature(path)
            prev = baseline.get(key)
            if prev is not None and sig != prev:
                changed.append(key)
            updates[key] = sig

        with self._lock:
            self._watch_baseline.update(updates)

        return tuple(changed)

    def handle_signal(self, signum: int, _frame: Any = None) -> None:
        """Signal handler that safely triggers an immediate wake."""
        self.wake(reason=f"signal:{signum}")

    def install_signal_wake(self, signals: Sequence[int] | None = None) -> tuple[int, ...]:
        """Install :meth:`handle_signal` for the given OS signals."""
        if signals is None:
            candidates = [signal.SIGINT, signal.SIGTERM]
            if hasattr(signal, "SIGBREAK"):
                candidates.append(signal.SIGBREAK)  # type: ignore[attr-defined]
            signals = tuple(candidates)

        installed: list[int] = []
        for sig in signals:
            prev = signal.getsignal(sig)
            signal.signal(sig, self.handle_signal)
            self._installed_signals[sig] = prev
            installed.append(sig)
        return tuple(installed)

    def restore_signal_handlers(self) -> None:
        """Restore signal handlers previously replaced by :meth:`install_signal_wake`."""
        for sig, prev in list(self._installed_signals.items()):
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass
        self._installed_signals.clear()

    def _effective_interval_seconds(self) -> float:
        game_active = self._probe_game_active()
        with self._lock:
            self._sample_resources_locked()
            self._game_pause_active = game_active
            base_interval = self._compute_base_interval_locked()
            effective = base_interval * self._throttle_factor
            if game_active:
                effective = max(effective, self._game_pause_interval)
        return self._apply_jitter(effective)

    def wait(self, timeout: float | None = None) -> WakeEvent:
        """Sleep on ``threading.Event`` until notified, stopped, fs-change, or timeout.

        When no ``watch_paths`` are registered, this executes a single pure
        ``threading.Event.wait(timeout)`` call with zero polling.
        """
        start = self._wall_clock()
        if timeout is None:
            target_timeout = self._effective_interval_seconds()
        else:
            if not _is_finite_real(timeout):
                raise ValueError(f"timeout must be a finite float, got {timeout!r}")
            target_timeout = max(0.0, float(timeout))

        with self._lock:
            if self._stopped:
                reason = self._pending_reason or "stop"
                return WakeEvent(
                    reason=reason,
                    woken=True,
                    stopped=True,
                    slept_seconds=0.0,
                    interval_seconds=target_timeout,
                )
            has_watches = bool(self._watch_paths)

        if not has_watches:
            woken = self._wake_event.wait(timeout=target_timeout)
            elapsed = max(0.0, self._wall_clock() - start)
            if woken:
                with self._lock:
                    reason = self._pending_reason or "wake"
                    stopped = self._stopped
                    if not stopped:
                        self._pending_reason = None
                        self._wake_event.clear()
                return WakeEvent(
                    reason=reason,
                    woken=True,
                    stopped=stopped,
                    slept_seconds=elapsed,
                    interval_seconds=target_timeout,
                )
            with self._lock:
                self._last_wake_reason = "timeout"
            return WakeEvent(
                reason="timeout",
                woken=False,
                stopped=False,
                slept_seconds=elapsed,
                interval_seconds=target_timeout,
            )

        deadline = start + target_timeout
        poll_step = self.config.watch_poll_interval
        while True:
            changed = self._check_watch_paths()
            if changed:
                elapsed = max(0.0, self._wall_clock() - start)
                with self._lock:
                    self._last_wake_reason = "fs_change"
                    self._wake_count += 1
                    stopped = self._stopped
                return WakeEvent(
                    reason="fs_change",
                    woken=True,
                    stopped=stopped,
                    slept_seconds=elapsed,
                    interval_seconds=target_timeout,
                    changed_paths=changed,
                )

            remaining = deadline - self._wall_clock()
            if remaining <= 0.0:
                elapsed = max(0.0, self._wall_clock() - start)
                with self._lock:
                    self._last_wake_reason = "timeout"
                return WakeEvent(
                    reason="timeout",
                    woken=False,
                    stopped=False,
                    slept_seconds=elapsed,
                    interval_seconds=target_timeout,
                )

            woken = self._wake_event.wait(timeout=min(poll_step, remaining))
            if woken:
                elapsed = max(0.0, self._wall_clock() - start)
                with self._lock:
                    reason = self._pending_reason or "wake"
                    stopped = self._stopped
                    if not stopped:
                        self._pending_reason = None
                        self._wake_event.clear()
                return WakeEvent(
                    reason=reason,
                    woken=True,
                    stopped=stopped,
                    slept_seconds=elapsed,
                    interval_seconds=target_timeout,
                )

    def sleep(self, timeout: float | None = None) -> WakeEvent:
        """Alias for :meth:`wait`."""
        return self.wait(timeout=timeout)

    def snapshot(self) -> dict[str, Any]:
        """Return structured telemetry for observability and tests."""
        with self._lock:
            base_interval = self._compute_base_interval_locked()
            effective = base_interval * self._throttle_factor
            last_headroom = self._last_headroom
            last_desktop = self._last_desktop_decision
            return {
                "current_interval": round(base_interval, 6),
                "effective_interval": round(effective, 6),
                "idle_streak": self._idle_streak,
                "wake_count": self._wake_count,
                "last_wake_reason": self._last_wake_reason,
                "is_stopped": self._stopped,
                "cpu_pct": round(self._cpu_pct, 4),
                "rss_mb": self._rss_mb,
                "throttled": self._throttled,
                "throttle_factor": round(self._throttle_factor, 4),
                "backoff_schedule": self.config.backoff_schedule,
                "cpu_budget_pct": self.config.cpu_budget_pct,
                "rss_soft_limit_mb": self.config.rss_soft_limit_mb,
                "max_throttle_factor": self.config.max_throttle_factor,
                "watch_paths": tuple(str(p) for p in self._watch_paths),
                "cross_repo_pressure_level": (
                    last_headroom.pressure_level if last_headroom is not None else None
                ),
                "cross_repo_active_tenants": (
                    last_headroom.active_tenants if last_headroom is not None else None
                ),
                "cross_repo_pacing_multiplier": (
                    last_headroom.pacing_multiplier if last_headroom is not None else None
                ),
                "desktop_active_seats": (
                    last_desktop.active_seats if last_desktop is not None else 0
                ),
                "desktop_human_priority_yielding": (
                    last_desktop.human_priority_yielding if last_desktop is not None else False
                ),
                "desktop_backpressure_level": (
                    last_desktop.backpressure_level if last_desktop is not None else "nominal"
                ),
                "desktop_pacing_multiplier": (
                    last_desktop.pacing_multiplier if last_desktop is not None else 1.0
                ),
                "desktop_recommended_wgc_fps_scale": (
                    last_desktop.recommended_wgc_fps_scale if last_desktop is not None else 1.0
                ),
                "game_pause_active": self._game_pause_active,
            }
