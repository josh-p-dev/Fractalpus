"""Multi-round Desktop-1 focus-isolation endurance E2E proof crucible.

Pure Python 3.11+ stdlib module that composes three merged desktop-pool
primitives across ``N`` sequential rounds of concurrent virtual desktop seats
(Desktops 2..2+seats_per_round-1):

1. ``FocusIsolationTelemetry`` — verifies zero Desktop-1/primary/default focus
   steals, cross-seat desktop bleeds, or stale lease/epoch observations.
2. ``verify_human_yield_and_motion`` — verifies strict ``< max_yield_ms``
   human-input-yield latency and smooth hardware motion envelopes.
3. ``reap_multi_seat_leases`` — verifies zero orphaned desktop/audio/Chrome/lock
   leases survive round teardown.

Also samples process RSS (MB) and OS handle/FD count per round via pure stdlib
and fails closed if either linear growth slope exceeds the configured budget or
if any orphaned worktree is reported.
"""

from __future__ import annotations

import ctypes
import math
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.desktop_pool.focus_isolation_telemetry import (
    FocusIsolationTelemetry,
)
from fractalpus.desktop_pool.human_yield_motion_verifier import (
    DEFAULT_YIELD_LATENCY_THRESHOLD_MS,
    HumanYieldEvent,
    MotionEnvelopeConfig,
    MotionSample,
    verify_human_yield_and_motion,
)
from fractalpus.desktop_pool.multi_seat_lease_reaper import (
    SeatLeaseRecord,
    reap_multi_seat_leases,
)

SCHEMA = "FocusEnduranceE2EProofV1"
DEFAULT_ROUNDS = 5
DEFAULT_SEATS_PER_ROUND = 2
DEFAULT_MAX_RSS_SLOPE_MB_PER_ROUND = 5.0
DEFAULT_MAX_HANDLE_SLOPE_PER_ROUND = 10.0

__all__ = [
    "DEFAULT_MAX_HANDLE_SLOPE_PER_ROUND",
    "DEFAULT_MAX_RSS_SLOPE_MB_PER_ROUND",
    "DEFAULT_ROUNDS",
    "DEFAULT_SEATS_PER_ROUND",
    "SCHEMA",
    "FocusEnduranceConfig",
    "FocusEnduranceReceipt",
    "RoundTelemetry",
    "compute_linear_slope",
    "run_focus_endurance_e2e_proof",
    "sample_process_handle_count",
    "sample_process_rss_mb",
]

FocusObserver = Callable[
    [int, int, FocusIsolationTelemetry, str, str, int, str, int, str],
    None,
]
YieldMotionProvider = Callable[
    [int, int, str],
    tuple[HumanYieldEvent, Sequence[MotionSample]],
]
LeaseProvider = Callable[[int], Sequence[SeatLeaseRecord]]
WorktreeOrphanCounter = Callable[[int], int]
RssSampler = Callable[[int], float]
HandleSampler = Callable[[int], int]


def _is_positive_finite(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value)) and float(value) > 0.0


def _is_positive_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


@dataclass(frozen=True)
class FocusEnduranceConfig:
    """Configuration and fail-closed thresholds for the endurance proof."""

    rounds: int = DEFAULT_ROUNDS
    seats_per_round: int = DEFAULT_SEATS_PER_ROUND
    max_yield_ms: float = DEFAULT_YIELD_LATENCY_THRESHOLD_MS
    max_rss_slope_mb_per_round: float = DEFAULT_MAX_RSS_SLOPE_MB_PER_ROUND
    max_handle_slope_per_round: float = DEFAULT_MAX_HANDLE_SLOPE_PER_ROUND
    max_step_distance_px: float = 250.0
    max_velocity_px_per_ms: float = 8.0

    def __post_init__(self) -> None:
        if not _is_positive_int(self.rounds):
            raise ValueError(f"rounds must be a positive int, got {self.rounds!r}")
        if not _is_positive_int(self.seats_per_round):
            raise ValueError(
                f"seats_per_round must be a positive int, got {self.seats_per_round!r}"
            )
        for field_name in (
            "max_yield_ms",
            "max_rss_slope_mb_per_round",
            "max_handle_slope_per_round",
            "max_step_distance_px",
            "max_velocity_px_per_ms",
        ):
            val = getattr(self, field_name)
            if not _is_positive_finite(val):
                raise ValueError(
                    f"{field_name} must be finite and positive, got {val!r}"
                )


@dataclass(frozen=True)
class RoundTelemetry:
    """Per-round telemetry receipt emitted by the endurance proof."""

    round_index: int
    ok: bool
    desktop1_focus_thefts: int
    max_yield_latency_ms: float | None
    rss_mb: float
    handle_count: int
    orphaned_leases: int
    orphaned_worktrees: int
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize this round telemetry receipt to a JSON-compatible dict."""
        return {
            "round_index": self.round_index,
            "ok": self.ok,
            "desktop1_focus_thefts": self.desktop1_focus_thefts,
            "max_yield_latency_ms": self.max_yield_latency_ms,
            "rss_mb": self.rss_mb,
            "handle_count": self.handle_count,
            "orphaned_leases": self.orphaned_leases,
            "orphaned_worktrees": self.orphaned_worktrees,
            "violations": list(self.violations),
        }


@dataclass(frozen=True)
class FocusEnduranceReceipt:
    """Aggregate receipt for the multi-round focus-isolation endurance proof."""

    schema: str
    ok: bool
    rounds_completed: int
    desktop1_focus_thefts: int
    max_yield_latency_ms: float | None
    rss_slope_mb_per_round: float
    handle_slope_per_round: float
    orphaned_leases: int
    orphaned_worktrees: int
    violations: tuple[str, ...]
    round_receipts: tuple[RoundTelemetry, ...]
    evidence_kind: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this aggregate receipt to a JSON-compatible dict."""
        return {
            "schema": self.schema,
            "ok": self.ok,
            "rounds_completed": self.rounds_completed,
            "desktop1_focus_thefts": self.desktop1_focus_thefts,
            "max_yield_latency_ms": self.max_yield_latency_ms,
            "rss_slope_mb_per_round": self.rss_slope_mb_per_round,
            "handle_slope_per_round": self.handle_slope_per_round,
            "orphaned_leases": self.orphaned_leases,
            "orphaned_worktrees": self.orphaned_worktrees,
            "violations": list(self.violations),
            "round_receipts": [r.to_dict() for r in self.round_receipts],
            "evidence_kind": self.evidence_kind,
        }


def compute_linear_slope(values: Sequence[float]) -> float:
    """Compute the ordinary least-squares slope over indices ``0..n-1``.

    Returns ``0.0`` when fewer than two samples are provided.
    """
    n = len(values)
    if n < 2:
        return 0.0
    xs = [float(i) for i in range(n)]
    ys = [float(v) for v in values]
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom == 0.0:
        return 0.0
    numer = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    return numer / denom


def sample_process_rss_mb() -> float:
    """Sample current process Resident Set Size (RSS) in MB using stdlib only."""
    if sys.platform == "win32":
        try:
            class _ProcessMemoryCounters(ctypes.Structure):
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

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ok = ctypes.windll.psapi.GetProcessMemoryInfo(
                handle,
                ctypes.byref(counters),
                counters.cb,
            )
            if ok:
                return float(counters.WorkingSetSize) / (1024.0 * 1024.0)
        except OSError:
            return 0.0
        return 0.0

    # POSIX: prefer /proc/self/statm when available
    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            parts = fh.read().split()
            if len(parts) >= 2:
                rss_pages = int(parts[1])
                page_size = os.sysconf("SC_PAGE_SIZE")
                return float(rss_pages * page_size) / (1024.0 * 1024.0)
    except (OSError, ValueError):
        pass

    try:
        import resource

        ru_maxrss = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if sys.platform == "darwin":
            return ru_maxrss / (1024.0 * 1024.0)
        return ru_maxrss / 1024.0
    except (ImportError, OSError, ValueError):
        return 0.0


def sample_process_handle_count() -> int:
    """Sample current process OS handle / open FD count using stdlib only."""
    if sys.platform == "win32":
        try:
            count = ctypes.c_ulong(0)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ok = ctypes.windll.kernel32.GetProcessHandleCount(
                handle,
                ctypes.byref(count),
            )
            if ok:
                return int(count.value)
        except OSError:
            return 0
        return 0

    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return 0


def _default_focus_observation(
    telemetry: FocusIsolationTelemetry,
    desktop_id: str,
    seat_id: str,
    desktop_index: int,
    hdesk_uri: str,
    epoch: int,
    lease_token: str,
) -> None:
    telemetry.mark_active(
        desktop_id,
        epoch=epoch,
        lease_token=lease_token,
        foreground_window=f"win-{seat_id}",
        foreground_desktop_index=desktop_index,
        foreground_desktop_uri=hdesk_uri,
    )


def _default_yield_and_motion(
    round_index: int,
    seat_index: int,
    seat_id: str,
) -> tuple[HumanYieldEvent, Sequence[MotionSample]]:
    base_ts = float((round_index * 1000) + (seat_index * 100))
    event = HumanYieldEvent(
        human_input_ts_ms=base_ts,
        agent_yield_ts_ms=base_ts + 4.0,
        seat_id=seat_id,
        input_origin="hardware_os",
        yielded=True,
    )
    samples = (
        MotionSample(x=100.0, y=100.0, timestamp_ms=base_ts + 1.0, input_origin="hardware_os"),
        MotionSample(x=120.0, y=110.0, timestamp_ms=base_ts + 11.0, input_origin="hardware_os"),
        MotionSample(x=140.0, y=120.0, timestamp_ms=base_ts + 21.0, input_origin="hardware_os"),
    )
    return event, samples


def _default_round_leases(
    round_index: int,
    seats_per_round: int,
    effective_now_ms: int,
) -> list[SeatLeaseRecord]:
    leases: list[SeatLeaseRecord] = []
    for seat_index in range(seats_per_round):
        seat_id = f"seat-r{round_index}-s{seat_index}"
        leases.append(
            SeatLeaseRecord(
                lease_id=f"lease-{seat_id}",
                holder_cid=f"cid-{seat_id}",
                pid=os.getpid(),
                expires_at_ms=effective_now_ms - 1000,
                status="released",
                resource_kind="desktop",
                seat_id=seat_id,
                pid_alive=False,
            )
        )
    return leases


def run_focus_endurance_e2e_proof(
    config: FocusEnduranceConfig | None = None,
    *,
    focus_observer: FocusObserver | None = None,
    yield_motion_provider: YieldMotionProvider | None = None,
    lease_provider: LeaseProvider | None = None,
    worktree_orphan_counter: WorktreeOrphanCounter | None = None,
    rss_sampler: RssSampler | None = None,
    handle_sampler: HandleSampler | None = None,
    now_ms: int | None = None,
    evidence_kind: str = "deterministic_e2e_proof",
) -> FocusEnduranceReceipt:
    """Execute the multi-round Desktop-1 focus-isolation endurance proof."""
    cfg = config if config is not None else FocusEnduranceConfig()
    effective_now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    motion_cfg = MotionEnvelopeConfig(
        max_yield_latency_ms=cfg.max_yield_ms,
        max_step_distance_px=cfg.max_step_distance_px,
        max_velocity_px_per_ms=cfg.max_velocity_px_per_ms,
    )

    round_receipts: list[RoundTelemetry] = []
    all_violations: list[str] = []
    rss_samples: list[float] = []
    handle_samples: list[float] = []
    total_focus_thefts = 0
    total_orphaned_leases = 0
    total_orphaned_worktrees = 0
    global_max_yield_ms: float | None = None

    for round_index in range(cfg.rounds):
        round_violations: list[str] = []
        telemetry = FocusIsolationTelemetry()
        round_max_yield_ms: float | None = None

        for seat_index in range(cfg.seats_per_round):
            desktop_index = 2 + seat_index
            desktop_id = f"desktop-r{round_index}-d{desktop_index}"
            seat_id = f"seat-r{round_index}-s{seat_index}"
            hdesk_uri = f"hdesk://desktop-{desktop_index}"
            epoch = round_index + 1
            lease_token = f"tok-r{round_index}-s{seat_index}"

            telemetry.register_lease(
                desktop_id=desktop_id,
                seat_id=seat_id,
                desktop_index=desktop_index,
                hdesk_uri=hdesk_uri,
                epoch=epoch,
                lease_token=lease_token,
            )

            if focus_observer is not None:
                focus_observer(
                    round_index,
                    seat_index,
                    telemetry,
                    desktop_id,
                    seat_id,
                    desktop_index,
                    hdesk_uri,
                    epoch,
                    lease_token,
                )
            else:
                _default_focus_observation(
                    telemetry,
                    desktop_id,
                    seat_id,
                    desktop_index,
                    hdesk_uri,
                    epoch,
                    lease_token,
                )

            telemetry.finalize_lease(desktop_id)

            if yield_motion_provider is not None:
                event, samples = yield_motion_provider(round_index, seat_index, seat_id)
            else:
                event, samples = _default_yield_and_motion(round_index, seat_index, seat_id)

            verdict = verify_human_yield_and_motion(event, samples, config=motion_cfg)
            observed_yield = verdict.yield_receipt.yield_latency_ms
            if observed_yield is not None:
                if round_max_yield_ms is None or observed_yield > round_max_yield_ms:
                    round_max_yield_ms = observed_yield
                if global_max_yield_ms is None or observed_yield > global_max_yield_ms:
                    global_max_yield_ms = observed_yield

            if not verdict.passed:
                for anomaly in verdict.anomalies:
                    round_violations.append(
                        f"round={round_index} seat={seat_id} yield_motion:{anomaly}"
                    )

        focus_summary = telemetry.summary()
        focus_steals = int(focus_summary.get("total_focus_steals", 0))
        failed_leases = int(focus_summary.get("failed_leases", 0))
        total_focus_thefts += focus_steals
        if focus_steals > 0:
            round_violations.append(
                f"round={round_index} desktop1_focus_thefts={focus_steals}"
            )
        if failed_leases > 0:
            round_violations.append(
                f"round={round_index} focus_failed_leases={failed_leases}"
            )

        if lease_provider is not None:
            leases = list(lease_provider(round_index))
        else:
            leases = _default_round_leases(round_index, cfg.seats_per_round, effective_now_ms)

        reap_report = reap_multi_seat_leases(
            leases,
            now_ms=effective_now_ms,
            force_python=True,
        )
        orphaned_leases = int(reap_report.failed) + int(reap_report.remaining_active)
        total_orphaned_leases += orphaned_leases
        if reap_report.failed > 0:
            round_violations.append(
                f"round={round_index} lease_reap_failed={reap_report.failed}"
            )
        if reap_report.remaining_active > 0:
            round_violations.append(
                f"round={round_index} lease_remaining_active={reap_report.remaining_active}"
            )

        if worktree_orphan_counter is not None:
            orphaned_worktrees = int(worktree_orphan_counter(round_index))
        else:
            orphaned_worktrees = 0
        total_orphaned_worktrees += orphaned_worktrees
        if orphaned_worktrees > 0:
            round_violations.append(
                f"round={round_index} orphaned_worktrees={orphaned_worktrees}"
            )

        rss_mb = float(rss_sampler(round_index)) if rss_sampler is not None else sample_process_rss_mb()
        handle_count = (
            int(handle_sampler(round_index))
            if handle_sampler is not None
            else sample_process_handle_count()
        )
        rss_samples.append(rss_mb)
        handle_samples.append(float(handle_count))

        round_ok = not round_violations
        all_violations.extend(round_violations)
        round_receipts.append(
            RoundTelemetry(
                round_index=round_index,
                ok=round_ok,
                desktop1_focus_thefts=focus_steals,
                max_yield_latency_ms=round_max_yield_ms,
                rss_mb=rss_mb,
                handle_count=handle_count,
                orphaned_leases=orphaned_leases,
                orphaned_worktrees=orphaned_worktrees,
                violations=tuple(round_violations),
            )
        )

    rss_slope = compute_linear_slope(rss_samples)
    handle_slope = compute_linear_slope(handle_samples)

    if rss_slope > cfg.max_rss_slope_mb_per_round:
        all_violations.append(
            f"rss_slope_exceeded:{rss_slope:.4f}>{cfg.max_rss_slope_mb_per_round:.4f}"
        )
    if handle_slope > cfg.max_handle_slope_per_round:
        all_violations.append(
            f"handle_slope_exceeded:{handle_slope:.4f}>{cfg.max_handle_slope_per_round:.4f}"
        )

    return FocusEnduranceReceipt(
        schema=SCHEMA,
        ok=not all_violations,
        rounds_completed=len(round_receipts),
        desktop1_focus_thefts=total_focus_thefts,
        max_yield_latency_ms=global_max_yield_ms,
        rss_slope_mb_per_round=rss_slope,
        handle_slope_per_round=handle_slope,
        orphaned_leases=total_orphaned_leases,
        orphaned_worktrees=total_orphaned_worktrees,
        violations=tuple(all_violations),
        round_receipts=tuple(round_receipts),
        evidence_kind=evidence_kind,
    )
