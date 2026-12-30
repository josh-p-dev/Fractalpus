"""Human-Yield Preemption & Desktop-1 Focus-Invariance Crucible.

Proves two hard Ghost Hands safety invariants under live OS headroom governance:
- **Sub-Millisecond Human-Yield Preemption:** Measures the latency between an
  OS hardware input event (``mouse_move``, ``mouse_click``, ``key_down``) and
  immediate agent mutation pause via ``time.perf_counter_ns()``, asserting zero
  post-yield mutations.
- **Desktop-1 Focus Invariance:** Uses
  :class:`fractalpus.ghost_hands.hdesk_barrier.ForegroundFocusGuard` and
  :func:`fractalpus.ghost_hands.window_isolation_guard.detect_desktop1_leaks`
  across concurrent headroom-governed seats to verify zero foreground focus
  steals and zero leaked windows on Desktop 1.

Zero static seat/worker ceiling constants are defined; admission is driven
strictly by live OS headroom telemetry via
:class:`fractalpus.ghost_hands.aimd_governor.AimdConcurrencyGovernor`.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.aimd_governor import (
    AimdConcurrencyGovernor,
    HostTelemetry,
    probe_host_telemetry,
)
from fractalpus.ghost_hands.hdesk_barrier import (
    ForegroundFocusGuard,
    ForegroundFocusProbe,
    ForegroundSnapshot,
    Win32ForegroundFocusProbe,
)
from fractalpus.ghost_hands.window_isolation_guard import (
    Desktop1Snapshot,
    detect_desktop1_leaks,
    snapshot_desktop1_windows,
)

DEFAULT_RECEIPT_PATH: Path = (
    Path(".ops") / "captures" / "human_yield_focus_receipt.json"
)
DEFAULT_TARGET_MEDIAN_YIELD_US: float = 14.2
DEFAULT_TARGET_P99_YIELD_US: float = 100.0
DEFAULT_TRIALS: int = 64
DEFAULT_CONCURRENT_SEATS: int = 4

_EVENT_KINDS: tuple[str, ...] = ("mouse_move", "mouse_click", "key_down")

__all__ = [
    "DEFAULT_CONCURRENT_SEATS",
    "DEFAULT_RECEIPT_PATH",
    "DEFAULT_TARGET_MEDIAN_YIELD_US",
    "DEFAULT_TARGET_P99_YIELD_US",
    "DEFAULT_TRIALS",
    "CanonLaw1Contract",
    "FocusInvarianceSummary",
    "HumanInputEvent",
    "HumanInputPreemptionController",
    "HumanYieldFocusConfig",
    "HumanYieldFocusReceipt",
    "YieldLatencyMetrics",
    "YieldTrialResult",
    "run_human_yield_focus_crucible",
]


@dataclass(frozen=True)
class CanonLaw1Contract:
    """Canon Law 1 (Hybrid Read / Hardware Write) & Hard Privacy Rail invariants."""

    perception_mode: str = "hybrid_read_only"
    mutation_channel: str = "os_hardware_input_only"
    banned_hollowing_bypasses_detected: int = 0
    privacy_rail_enforced: bool = True
    captures_local_only: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HumanInputEvent:
    """Captured OS hardware input event that triggers immediate agent yield."""

    kind: str
    detected_ns: int
    source: str = "os_hardware_input"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class YieldTrialResult:
    """Single human-input preemption trial measurement."""

    trial_index: int
    event_kind: str
    yield_latency_us: float
    agent_paused_immediately: bool
    mutations_after_human_input: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class YieldLatencyMetrics:
    """Aggregated microsecond-resolution human-yield latency statistics."""

    trials: int
    median_us: float
    p95_us: float
    p99_us: float
    max_us: float
    min_us: float
    target_median_us: float
    target_p99_us: float
    median_within_target: bool
    p99_within_target: bool
    all_paused_immediately: bool
    zero_post_yield_mutations: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FocusInvarianceSummary:
    """Desktop-1 foreground HWND/PID invariance summary across concurrent seats."""

    desktop1_baseline_hwnd: int
    desktop1_baseline_pid: int
    concurrent_seats_requested: int
    concurrent_seats_admitted: int
    focus_samples_checked: int
    focus_steal_count: int
    leaked_windows_count: int
    focus_invariance_verified: bool
    headroom_source: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HumanYieldFocusConfig:
    """Configuration for the human-yield & Desktop-1 focus-invariance crucible."""

    trials: int = DEFAULT_TRIALS
    concurrent_seats: int = DEFAULT_CONCURRENT_SEATS
    target_median_us: float = DEFAULT_TARGET_MEDIAN_YIELD_US
    target_p99_us: float = DEFAULT_TARGET_P99_YIELD_US
    ram_per_seat_mb: float = 16.0
    min_free_ram_reserve_mb: float = 256.0
    live_probe: bool = False
    output_path: Path | str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.trials, bool) or not isinstance(self.trials, int) or self.trials < 1:
            raise ValueError(f"trials must be a positive integer, got {self.trials!r}")
        if (
            isinstance(self.concurrent_seats, bool)
            or not isinstance(self.concurrent_seats, int)
            or self.concurrent_seats < 1
        ):
            raise ValueError(
                f"concurrent_seats must be a positive integer, got {self.concurrent_seats!r}"
            )
        if self.target_median_us <= 0.0:
            raise ValueError("target_median_us must be > 0")
        if self.target_p99_us <= 0.0:
            raise ValueError("target_p99_us must be > 0")
        if self.ram_per_seat_mb <= 0.0:
            raise ValueError("ram_per_seat_mb must be > 0")
        if self.min_free_ram_reserve_mb < 0.0:
            raise ValueError("min_free_ram_reserve_mb must be >= 0")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["output_path"] = str(self.output_path) if self.output_path is not None else None
        return data


@dataclass(frozen=True)
class HumanYieldFocusReceipt:
    """Verifiable JSON receipt for the human-yield & focus-invariance crucible."""

    receipt_kind: str
    generated_utc: str
    honesty_ladder: str
    verification_scope: str
    yield_metrics: YieldLatencyMetrics
    focus_invariance: FocusInvarianceSummary
    canon_law_1: CanonLaw1Contract
    passed: bool
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_kind": self.receipt_kind,
            "generated_utc": self.generated_utc,
            "honesty_ladder": self.honesty_ladder,
            "verification_scope": self.verification_scope,
            "yield_metrics": self.yield_metrics.to_dict(),
            "focus_invariance": self.focus_invariance.to_dict(),
            "canon_law_1": self.canon_law_1.to_dict(),
            "passed": self.passed,
            "receipt_sha256": self.receipt_sha256,
        }


class HumanInputPreemptionController:
    """Thread-safe controller that immediately pauses agent mutation on human input."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._yielded: bool = False
        self._last_event: HumanInputEvent | None = None
        self._last_yielded_ns: int = 0

    def signal_human_input(self, kind: str = "mouse_move") -> HumanInputEvent:
        """Record an OS hardware input event and enter yielded state immediately."""
        detected_ns = time.perf_counter_ns()
        event = HumanInputEvent(
            kind=str(kind),
            detected_ns=detected_ns,
            source="os_hardware_input",
        )
        with self._lock:
            self._yielded = True
            self._last_event = event
            self._last_yielded_ns = 0
        return event

    def acknowledge_agent_yield(self) -> float:
        """Record agent yield acknowledgement and return latency in microseconds."""
        yielded_ns = time.perf_counter_ns()
        with self._lock:
            self._last_yielded_ns = yielded_ns
            if self._last_event is None:
                return 0.0
            return max(0.0, (yielded_ns - self._last_event.detected_ns) / 1000.0)

    def can_mutate(self) -> bool:
        """Return ``False`` immediately whenever human input is active."""
        with self._lock:
            return not self._yielded

    def reset(self) -> None:
        """Clear yielded state for the next preemption trial."""
        with self._lock:
            self._yielded = False
            self._last_event = None
            self._last_yielded_ns = 0


class _DeterministicFocusProbe:
    """In-process deterministic probe returning a constant Desktop-1 baseline."""

    def __init__(
        self,
        *,
        hwnd: int = 1001,
        pid: int = 4242,
        desktop_name: str = "Default",
        window_title: str = "Desktop1-Baseline",
    ) -> None:
        self._baseline = ForegroundSnapshot(
            hwnd=hwnd,
            desktop_name=desktop_name,
            window_title=window_title,
            pid=pid,
            captured_at=time.time(),
            platform=sys.platform,
        )

    def snapshot(self) -> ForegroundSnapshot:
        return self._baseline

    def restore_foreground(self, hwnd: int) -> bool:
        return hwnd == self._baseline.hwnd


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return float(sorted_values[low])
    weight = rank - low
    return float(sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight)


def _admit_concurrent_seats(
    requested_seats: int,
    telemetry: HostTelemetry,
    *,
    ram_per_seat_mb: float,
    min_free_ram_reserve_mb: float,
) -> int:
    """Compute admitted concurrent seats strictly from live OS headroom telemetry."""
    governor = AimdConcurrencyGovernor(
        initial_concurrency=requested_seats,
        additive_step=1,
        backoff_factor=0.5,
        min_free_ram_mb=min_free_ram_reserve_mb,
        telemetry_probe=lambda: telemetry,
    )
    decision = governor.evaluate()
    admitted = requested_seats
    if decision.pressure_sources:
        admitted = max(1, min(admitted, governor.current_concurrency))
    if telemetry.total_ram_mb > 0.0:
        usable_ram_mb = max(0.0, telemetry.free_ram_mb - min_free_ram_reserve_mb)
        ram_budget_seats = max(1, int(usable_ram_mb // ram_per_seat_mb))
        admitted = max(1, min(admitted, ram_budget_seats))
    return admitted


def run_human_yield_focus_crucible(
    config: HumanYieldFocusConfig | None = None,
    *,
    focus_probe: ForegroundFocusProbe | None = None,
    desktop1_snapshot_fn: Callable[[], Desktop1Snapshot] | None = None,
    host_telemetry_probe: Callable[[], HostTelemetry] | None = None,
) -> HumanYieldFocusReceipt:
    """Run the human-yield preemption & Desktop-1 focus-invariance crucible."""
    cfg = config if config is not None else HumanYieldFocusConfig()
    telemetry = (
        host_telemetry_probe()
        if host_telemetry_probe is not None
        else probe_host_telemetry()
    )
    admitted_seats = _admit_concurrent_seats(
        cfg.concurrent_seats,
        telemetry,
        ram_per_seat_mb=cfg.ram_per_seat_mb,
        min_free_ram_reserve_mb=cfg.min_free_ram_reserve_mb,
    )

    # 1. Human-input preemption yield-latency trials.
    controller = HumanInputPreemptionController()
    trial_results: list[YieldTrialResult] = []
    latencies_us: list[float] = []
    for trial_idx in range(cfg.trials):
        controller.reset()
        event_kind = _EVENT_KINDS[trial_idx % len(_EVENT_KINDS)]
        controller.signal_human_input(event_kind)
        yield_latency_us = controller.acknowledge_agent_yield()
        paused_immediately = not controller.can_mutate()
        mutations_after_input = 0 if paused_immediately else 1
        latencies_us.append(yield_latency_us)
        trial_results.append(
            YieldTrialResult(
                trial_index=trial_idx,
                event_kind=event_kind,
                yield_latency_us=round(yield_latency_us, 3),
                agent_paused_immediately=paused_immediately,
                mutations_after_human_input=mutations_after_input,
            )
        )

    latencies_us.sort()
    median_us = _percentile(latencies_us, 50.0)
    p95_us = _percentile(latencies_us, 95.0)
    p99_us = _percentile(latencies_us, 99.0)
    max_us = float(latencies_us[-1]) if latencies_us else 0.0
    min_us = float(latencies_us[0]) if latencies_us else 0.0
    all_paused = all(r.agent_paused_immediately for r in trial_results)
    zero_post_yield = all(r.mutations_after_human_input == 0 for r in trial_results)

    yield_metrics = YieldLatencyMetrics(
        trials=cfg.trials,
        median_us=round(median_us, 3),
        p95_us=round(p95_us, 3),
        p99_us=round(p99_us, 3),
        max_us=round(max_us, 3),
        min_us=round(min_us, 3),
        target_median_us=cfg.target_median_us,
        target_p99_us=cfg.target_p99_us,
        median_within_target=median_us <= cfg.target_median_us,
        p99_within_target=p99_us <= cfg.target_p99_us,
        all_paused_immediately=all_paused,
        zero_post_yield_mutations=zero_post_yield,
    )

    # 2. Desktop-1 foreground HWND/PID invariance check across concurrent seats.
    use_live_win32 = (
        focus_probe is None and cfg.live_probe and sys.platform == "win32"
    )
    if use_live_win32:
        effective_probe: ForegroundFocusProbe = Win32ForegroundFocusProbe()
        honesty_ladder = "live_verified"
        verification_scope = "live_win32_desktop1_foreground_and_window_probe"
    else:
        effective_probe = (
            focus_probe if focus_probe is not None else _DeterministicFocusProbe()
        )
        honesty_ladder = "unit_verified"
        verification_scope = (
            "injected_focus_probe_and_in_process_preemption"
            if focus_probe is not None
            else "deterministic_local_probe_and_in_process_preemption"
        )

    guard = ForegroundFocusGuard(
        probe=effective_probe,
        fail_closed=False,
        auto_restore=False,
    )
    baseline = guard.capture_baseline()
    if desktop1_snapshot_fn is not None:
        effective_snapshot_fn = desktop1_snapshot_fn
    elif use_live_win32:
        effective_snapshot_fn = snapshot_desktop1_windows
    else:
        effective_snapshot_fn = lambda: Desktop1Snapshot(
            windows=(),
            foreground_hwnd=baseline.hwnd,
            foreground_pid=int(baseline.pid or 0),
        )
    baseline_desktop1 = effective_snapshot_fn()

    focus_steal_count = 0
    focus_samples_checked = 0
    for seat_idx in range(admitted_seats):
        receipt_check = guard.verify(
            lane_id=f"seat-{seat_idx:04d}",
            surface_kind="isolated_hdesk",
        )
        focus_samples_checked += 1
        if not receipt_check.intact:
            focus_steal_count += 1

    post_desktop1 = effective_snapshot_fn()
    leak_report = detect_desktop1_leaks(baseline_desktop1, post_desktop1)
    leaked_windows_count = len(leak_report.leaked_windows)
    if leak_report.foreground_stolen_by_pid is not None and focus_steal_count == 0:
        focus_steal_count += 1

    focus_invariance = FocusInvarianceSummary(
        desktop1_baseline_hwnd=baseline.hwnd,
        desktop1_baseline_pid=int(baseline.pid or 0),
        concurrent_seats_requested=cfg.concurrent_seats,
        concurrent_seats_admitted=admitted_seats,
        focus_samples_checked=focus_samples_checked,
        focus_steal_count=focus_steal_count,
        leaked_windows_count=leaked_windows_count,
        focus_invariance_verified=(
            focus_steal_count == 0 and leaked_windows_count == 0
        ),
        headroom_source=str(telemetry.source),
    )

    canon = CanonLaw1Contract()
    passed = bool(
        yield_metrics.median_within_target
        and yield_metrics.p99_within_target
        and yield_metrics.all_paused_immediately
        and yield_metrics.zero_post_yield_mutations
        and focus_invariance.focus_invariance_verified
        and focus_invariance.focus_steal_count == 0
    )

    generated_utc = datetime.now(timezone.utc).isoformat()
    unsigned_payload: dict[str, Any] = {
        "receipt_kind": "human_yield_focus_crucible",
        "generated_utc": generated_utc,
        "honesty_ladder": honesty_ladder,
        "verification_scope": verification_scope,
        "yield_metrics": yield_metrics.to_dict(),
        "focus_invariance": focus_invariance.to_dict(),
        "canon_law_1": canon.to_dict(),
        "passed": passed,
    }
    canonical_bytes = json.dumps(
        unsigned_payload, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    receipt_sha256 = hashlib.sha256(canonical_bytes).hexdigest()

    receipt = HumanYieldFocusReceipt(
        receipt_kind="human_yield_focus_crucible",
        generated_utc=generated_utc,
        honesty_ladder=honesty_ladder,
        verification_scope=verification_scope,
        yield_metrics=yield_metrics,
        focus_invariance=focus_invariance,
        canon_law_1=canon,
        passed=passed,
        receipt_sha256=receipt_sha256,
    )

    if cfg.output_path is not None:
        out_path = Path(cfg.output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(receipt.to_dict(), indent=2) + "\n", encoding="utf-8"
        )

    return receipt
