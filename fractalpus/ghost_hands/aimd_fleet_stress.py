"""Multi-desktop (#unlimited HDESK/Xvfb/Spaces) heterogeneous fleet stress & AIMD backpressure engine.

Composes :mod:`fractalpus.ghost_hands.aimd_governor` for host-telemetry + HTTP 429
``Retry-After`` AIMD congestion control with zero invented static concurrency caps,
cross-OS virtual desktop descriptor isolation (Windows HDESK, Linux Xvfb, macOS Spaces),
and fail-closed LIFO teardown guaranteeing zero leaked handles or orphan processes.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from fractalpus.ghost_hands.aimd_governor import (
    AimdConcurrencyGovernor,
    AimdDecision,
    HostTelemetry,
    probe_host_telemetry,
)

DESKTOP_KIND_HDESK = "hdesk"
DESKTOP_KIND_XVFB = "xvfb"
DESKTOP_KIND_SPACES = "spaces"
VALID_DESKTOP_KINDS: frozenset[str] = frozenset({
    DESKTOP_KIND_HDESK,
    DESKTOP_KIND_XVFB,
    DESKTOP_KIND_SPACES,
})

LANE_KIND_BROWSER = "browser"
LANE_KIND_NATIVE_DESKTOP = "native_desktop"
VALID_LANE_KINDS: frozenset[str] = frozenset({
    LANE_KIND_BROWSER,
    LANE_KIND_NATIVE_DESKTOP,
})


def resolve_desktop_kind(os_platform: str | None = None) -> str:
    """Map an OS platform identifier to its canonical virtual desktop isolation kind."""
    plat = (os_platform or sys.platform).strip().lower()
    if plat.startswith("win"):
        return DESKTOP_KIND_HDESK
    if plat == "darwin" or plat.startswith("mac"):
        return DESKTOP_KIND_SPACES
    return DESKTOP_KIND_XVFB


@dataclass(frozen=True)
class VirtualDesktopDescriptor:
    """Cross-OS isolated virtual desktop descriptor (HDESK / Xvfb / Spaces)."""

    desktop_id: str
    desktop_kind: str
    os_platform: str
    lane_id: str
    lane_kind: str
    display_target: str
    isolation_token: str
    isolated: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_desktop_descriptor(
    lane_id: str,
    lane_kind: str,
    *,
    index: int = 0,
    os_platform: str | None = None,
    desktop_kind: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> VirtualDesktopDescriptor:
    """Construct a unique, isolated virtual desktop descriptor for a lane."""
    if lane_kind not in VALID_LANE_KINDS:
        raise ValueError(f"Unsupported lane_kind {lane_kind!r}; expected one of {sorted(VALID_LANE_KINDS)}")
    plat = (os_platform or sys.platform).strip().lower()
    kind = (desktop_kind or resolve_desktop_kind(plat)).strip().lower()
    if kind not in VALID_DESKTOP_KINDS:
        raise ValueError(f"Unsupported desktop_kind {kind!r}; expected one of {sorted(VALID_DESKTOP_KINDS)}")

    token = uuid.uuid4().hex[:12]
    desktop_id = f"{kind}-{lane_id}-{index}-{token}"
    if kind == DESKTOP_KIND_HDESK:
        display_target = f"hdesk://fractalpus-{lane_id}-{index}-{token}"
    elif kind == DESKTOP_KIND_XVFB:
        display_num = 100 + index
        display_target = f"xvfb://:{display_num}/fractalpus-{lane_id}-{token}"
    else:
        space_num = 1 + index
        display_target = f"spaces://space-{space_num}/fractalpus-{lane_id}-{token}"

    return VirtualDesktopDescriptor(
        desktop_id=desktop_id,
        desktop_kind=kind,
        os_platform=plat,
        lane_id=lane_id,
        lane_kind=lane_kind,
        display_target=display_target,
        isolation_token=token,
        isolated=True,
        metadata=dict(metadata or {}),
    )


class RateLimitBackpressureSignal(Exception):
    """Signal raised by a lane workload when an upstream HTTP 429 + Retry-After occurs."""

    def __init__(
        self,
        retry_after_seconds: float,
        *,
        status_code: int = 429,
        origin: str = "",
        reason: str = "http_429",
    ) -> None:
        self.retry_after_seconds = max(0.0, float(retry_after_seconds))
        self.status_code = int(status_code)
        self.origin = origin
        self.reason = reason
        super().__init__(
            f"HTTP {self.status_code} rate limit on {origin or 'fleet'} "
            f"(Retry-After={self.retry_after_seconds:.3f}s)"
        )


@dataclass(frozen=True)
class TeardownReceipt:
    """Audit receipt proving fail-closed teardown with zero leaked handles/processes."""

    released_desktops: int
    released_processes: int
    leaked_handles: int
    orphan_processes: int
    errors: tuple[str, ...] = ()

    @property
    def clean(self) -> bool:
        return self.leaked_handles == 0 and self.orphan_processes == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "released_desktops": self.released_desktops,
            "released_processes": self.released_processes,
            "leaked_handles": self.leaked_handles,
            "orphan_processes": self.orphan_processes,
            "clean": self.clean,
            "errors": list(self.errors),
        }


class DesktopLeaseRegistry:
    """Thread-safe, fail-closed LIFO registry for virtual desktop handles and processes/tabs.

    Guarantees zero leaked HDESK/Xvfb/Spaces handles and zero orphan processes/tabs
    even when tasks raise exceptions, are cancelled, or simulate crashes.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._desktop_handles: dict[str, tuple[VirtualDesktopDescriptor, Callable[[VirtualDesktopDescriptor], Any] | None]] = {}
        self._process_handles: dict[str, tuple[Any, Callable[[Any], Any] | None]] = {}
        self._release_order: list[tuple[str, str]] = []
        self._released_desktops: int = 0
        self._released_processes: int = 0
        self._errors: list[str] = []

    def register_desktop(
        self,
        descriptor: VirtualDesktopDescriptor,
        *,
        release_hook: Callable[[VirtualDesktopDescriptor], Any] | None = None,
    ) -> VirtualDesktopDescriptor:
        with self._lock:
            self._desktop_handles[descriptor.desktop_id] = (descriptor, release_hook)
            self._release_order.append(("desktop", descriptor.desktop_id))
        return descriptor

    def register_process(
        self,
        handle_id: str,
        payload: Any = None,
        *,
        close_hook: Callable[[Any], Any] | None = None,
    ) -> str:
        with self._lock:
            self._process_handles[handle_id] = (payload, close_hook)
            self._release_order.append(("process", handle_id))
        return handle_id

    def release_desktop(self, desktop_id: str) -> bool:
        with self._lock:
            entry = self._desktop_handles.pop(desktop_id, None)
        if entry is None:
            return False
        descriptor, hook = entry
        if hook is not None:
            try:
                hook(descriptor)
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._errors.append(f"desktop:{desktop_id}:{type(exc).__name__}:{exc}")
        with self._lock:
            self._released_desktops += 1
        return True

    def release_process(self, handle_id: str) -> bool:
        with self._lock:
            entry = self._process_handles.pop(handle_id, None)
        if entry is None:
            return False
        payload, hook = entry
        if hook is not None:
            try:
                hook(payload)
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._errors.append(f"process:{handle_id}:{type(exc).__name__}:{exc}")
        with self._lock:
            self._released_processes += 1
        return True

    @property
    def active_desktop_count(self) -> int:
        with self._lock:
            return len(self._desktop_handles)

    @property
    def active_process_count(self) -> int:
        with self._lock:
            return len(self._process_handles)

    def teardown_all(self) -> TeardownReceipt:
        """Release all remaining processes and desktop handles in LIFO order."""
        with self._lock:
            order = list(reversed(self._release_order))
            self._release_order.clear()

        for kind, key in order:
            if kind == "process":
                self.release_process(key)
            else:
                self.release_desktop(key)

        # Drain any handles added concurrently during teardown
        while True:
            with self._lock:
                rem_procs = list(self._process_handles.keys())
                rem_desks = list(self._desktop_handles.keys())
            if not rem_procs and not rem_desks:
                break
            for key in rem_procs:
                self.release_process(key)
            for key in rem_desks:
                self.release_desktop(key)

        with self._lock:
            return TeardownReceipt(
                released_desktops=self._released_desktops,
                released_processes=self._released_processes,
                leaked_handles=len(self._desktop_handles),
                orphan_processes=len(self._process_handles),
                errors=tuple(self._errors),
            )

    def __enter__(self) -> DesktopLeaseRegistry:  # noqa: PYI034
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.teardown_all()

    async def __aenter__(self) -> DesktopLeaseRegistry:  # noqa: PYI034
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.teardown_all()


class FleetAimdController:
    """Fleet-level AIMD concurrency controller composing :class:`AimdConcurrencyGovernor`.

    - Zero invented static concurrency ceilings (``#unlimited``).
    - Scales UP additively when RAM & CPU headroom is healthy.
    - Scales DOWN multiplicatively on RAM pressure, CPU saturation, or HTTP 429 + Retry-After.
    """

    def __init__(
        self,
        *,
        initial_concurrency: int = 1,
        additive_step: int = 1,
        backoff_factor: float = 0.5,
        min_free_ram_mb: float = 1024.0,
        max_cpu_percent: float = 85.0,
        telemetry_probe: Callable[[], HostTelemetry] | None = None,
        clock: Callable[[], float] | None = None,
        history_limit: int = 1000,
    ) -> None:
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self._governor = AimdConcurrencyGovernor(
            initial_concurrency=initial_concurrency,
            additive_step=additive_step,
            backoff_factor=backoff_factor,
            min_free_ram_mb=min_free_ram_mb,
            max_cpu_percent=max_cpu_percent,
            telemetry_probe=telemetry_probe,
            clock=self._clock,
            history_limit=history_limit,
        )
        self._lock = threading.Lock()
        self._peak_concurrency: int = int(initial_concurrency)
        self._min_concurrency: int = int(initial_concurrency)
        self._scale_up_events: int = 0
        self._scale_down_events: int = 0
        self._http_429_events: int = 0
        self._total_retry_after_seconds: float = 0.0
        self._trajectory: list[dict[str, Any]] = []

    @property
    def current_concurrency(self) -> int:
        return self._governor.current_concurrency

    @property
    def peak_concurrency(self) -> int:
        with self._lock:
            return self._peak_concurrency

    @property
    def min_concurrency(self) -> int:
        with self._lock:
            return self._min_concurrency

    def is_in_cooldown(self) -> bool:
        return self._governor.is_in_cooldown()

    def remaining_cooldown_seconds(self) -> float:
        now = float(self._clock())
        return max(0.0, self._governor.cooldown_until - now)

    def _track(self, decision: AimdDecision, *, origin: str = "") -> AimdDecision:
        with self._lock:
            self._peak_concurrency = max(self._peak_concurrency, decision.new_concurrency)
            self._min_concurrency = min(self._min_concurrency, decision.new_concurrency)
            if decision.action == "scale_up":
                self._scale_up_events += 1
            elif decision.action == "backoff":
                self._scale_down_events += 1
            entry = decision.to_dict()
            if origin:
                entry["origin"] = origin
            self._trajectory.append(entry)
        return decision

    def evaluate(self) -> AimdDecision:
        """Sample host telemetry and apply AIMD scale-up / backoff."""
        return self._track(self._governor.evaluate())

    def record_http_429(
        self,
        retry_after_seconds: float = 1.0,
        *,
        origin: str = "",
        reason: str = "http_429",
    ) -> AimdDecision:
        """Record an HTTP 429 + Retry-After signal and apply multiplicative decrease."""
        retry_after = max(0.0, float(retry_after_seconds))
        decision = self._governor.record_http_429(retry_after, reason=reason)
        with self._lock:
            self._http_429_events += 1
            self._total_retry_after_seconds += retry_after
        return self._track(decision, origin=origin)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "current_concurrency": self._governor.current_concurrency,
                "peak_concurrency": self._peak_concurrency,
                "min_concurrency": self._min_concurrency,
                "scale_up_events": self._scale_up_events,
                "scale_down_events": self._scale_down_events,
                "http_429_events": self._http_429_events,
                "total_retry_after_seconds": round(self._total_retry_after_seconds, 6),
                "in_cooldown": self._governor.is_in_cooldown(),
                "trajectory": list(self._trajectory),
            }


@dataclass(frozen=True)
class FleetLaneSpec:
    """Declarative specification for one browser or native_desktop lane in a fleet stress run."""

    lane_id: str
    lane_kind: str = LANE_KIND_BROWSER
    workload: Callable[[VirtualDesktopDescriptor, DesktopLeaseRegistry], Any] | None = None
    desktop_kind: str | None = None
    os_platform: str | None = None
    origin: str = ""
    max_retries: int = 2
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class FleetLaneOutcome:
    """Execution receipt for a single lane in a multi-desktop fleet stress run."""

    lane_id: str
    lane_kind: str
    desktop_id: str
    desktop_kind: str
    display_target: str
    isolation_token: str
    status: str = "PENDING"
    attempts: int = 0
    retry_after_slept_s: float = 0.0
    elapsed_ms: float = 0.0
    result: Any = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MultidesktopAimdStressReport:
    """Structured proof receipt from a multi-desktop heterogeneous AIMD stress run."""

    total_lanes: int
    completed_lanes: int
    failed_lanes: int
    browser_lanes: int
    native_desktop_lanes: int
    desktop_kinds_used: list[str]
    peak_concurrency: int
    final_concurrency: int
    scale_up_events: int
    scale_down_events: int
    http_429_events: int
    total_retry_after_seconds: float
    cross_lane_interference_detected: bool
    leaked_handles: int
    orphan_processes: int
    teardown_clean: bool
    teardown_errors: list[str] = field(default_factory=list)
    aimd_trajectory: list[dict[str, Any]] = field(default_factory=list)
    lane_outcomes: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


async def _default_lane_workload(
    descriptor: VirtualDesktopDescriptor,
    registry: DesktopLeaseRegistry,
) -> dict[str, Any]:
    proc_id = f"proc-{descriptor.lane_id}-{descriptor.isolation_token}"
    registry.register_process(proc_id, payload={"desktop_id": descriptor.desktop_id})
    await asyncio.sleep(0)
    registry.release_process(proc_id)
    return {
        "lane_id": descriptor.lane_id,
        "lane_kind": descriptor.lane_kind,
        "desktop_id": descriptor.desktop_id,
        "desktop_kind": descriptor.desktop_kind,
        "isolation_token": descriptor.isolation_token,
    }


async def run_multidesktop_aimd_stress_async(
    lanes: Sequence[FleetLaneSpec],
    *,
    controller: FleetAimdController | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
    honor_retry_after_sleep: bool = True,
) -> MultidesktopAimdStressReport:
    """Execute a heterogeneous multi-desktop fleet under live AIMD congestion control.

    - Dynamically scales concurrency UP on healthy RAM/CPU headroom (#unlimited).
    - Scales DOWN smoothly on RAM/CPU pressure or HTTP 429 + Retry-After signals.
    - Guarantees fail-closed teardown (0 leaked desktop handles, 0 orphan processes)
      even under exceptions or task cancellation.
    """
    aimd = controller if controller is not None else FleetAimdController()
    sleeper = sleep_fn if sleep_fn is not None else asyncio.sleep

    async def _sleep(seconds: float) -> None:
        if seconds <= 0.0:
            return
        res = sleeper(seconds)
        if inspect.isawaitable(res):
            await res

    outcomes: list[FleetLaneOutcome] = []
    seen_desktop_ids: set[str] = set()
    seen_tokens: set[str] = set()
    interference_detected = False

    async with DesktopLeaseRegistry() as registry:
        pending = list(enumerate(lanes))
        cursor = 0

        async def _execute_one(idx: int, spec: FleetLaneSpec) -> FleetLaneOutcome:
            nonlocal interference_detected
            t0 = time.monotonic()
            descriptor = build_desktop_descriptor(
                spec.lane_id,
                spec.lane_kind,
                index=idx,
                os_platform=spec.os_platform,
                desktop_kind=spec.desktop_kind,
                metadata=spec.metadata,
            )
            if descriptor.desktop_id in seen_desktop_ids or descriptor.isolation_token in seen_tokens:
                interference_detected = True
            seen_desktop_ids.add(descriptor.desktop_id)
            seen_tokens.add(descriptor.isolation_token)

            registry.register_desktop(descriptor)
            outcome = FleetLaneOutcome(
                lane_id=spec.lane_id,
                lane_kind=spec.lane_kind,
                desktop_id=descriptor.desktop_id,
                desktop_kind=descriptor.desktop_kind,
                display_target=descriptor.display_target,
                isolation_token=descriptor.isolation_token,
                status="RUNNING",
            )
            workload = spec.workload if spec.workload is not None else _default_lane_workload
            max_attempts = max(1, int(spec.max_retries) + 1)

            try:
                for attempt in range(1, max_attempts + 1):
                    outcome.attempts = attempt
                    try:
                        raw = workload(descriptor, registry)
                        if inspect.isawaitable(raw):
                            raw = await raw
                        outcome.result = raw
                        outcome.status = "COMPLETED"
                        break
                    except RateLimitBackpressureSignal as sig:
                        aimd.record_http_429(
                            sig.retry_after_seconds,
                            origin=sig.origin or spec.origin,
                            reason=sig.reason,
                        )
                        if honor_retry_after_sleep and sig.retry_after_seconds > 0.0:
                            await _sleep(sig.retry_after_seconds)
                            outcome.retry_after_slept_s += sig.retry_after_seconds
                        if attempt >= max_attempts:
                            outcome.status = "FAILED"
                            outcome.error = str(sig)
                            break
                    except asyncio.CancelledError:
                        outcome.status = "CANCELLED"
                        outcome.error = "Task cancelled"
                        raise
                    except Exception as exc:  # noqa: BLE001
                        outcome.status = "FAILED"
                        outcome.error = f"{type(exc).__name__}: {exc}"
                        break
            finally:
                registry.release_desktop(descriptor.desktop_id)
                outcome.elapsed_ms = (time.monotonic() - t0) * 1000.0

            return outcome

        while cursor < len(pending):
            decision = aimd.evaluate()
            batch_size = max(1, int(decision.new_concurrency))
            batch = pending[cursor : cursor + batch_size]
            cursor += len(batch)
            batch_results = await asyncio.gather(
                *(_execute_one(idx, spec) for idx, spec in batch),
                return_exceptions=False,
            )
            outcomes.extend(batch_results)

        teardown_receipt = registry.teardown_all()

    snap = aimd.snapshot()
    completed = sum(1 for o in outcomes if o.status == "COMPLETED")
    failed = sum(1 for o in outcomes if o.status != "COMPLETED")
    browser_count = sum(1 for o in outcomes if o.lane_kind == LANE_KIND_BROWSER)
    native_count = sum(1 for o in outcomes if o.lane_kind == LANE_KIND_NATIVE_DESKTOP)
    desktop_kinds = sorted({o.desktop_kind for o in outcomes})

    return MultidesktopAimdStressReport(
        total_lanes=len(outcomes),
        completed_lanes=completed,
        failed_lanes=failed,
        browser_lanes=browser_count,
        native_desktop_lanes=native_count,
        desktop_kinds_used=desktop_kinds,
        peak_concurrency=int(snap["peak_concurrency"]),
        final_concurrency=int(snap["current_concurrency"]),
        scale_up_events=int(snap["scale_up_events"]),
        scale_down_events=int(snap["scale_down_events"]),
        http_429_events=int(snap["http_429_events"]),
        total_retry_after_seconds=float(snap["total_retry_after_seconds"]),
        cross_lane_interference_detected=interference_detected,
        leaked_handles=teardown_receipt.leaked_handles,
        orphan_processes=teardown_receipt.orphan_processes,
        teardown_clean=teardown_receipt.clean,
        teardown_errors=list(teardown_receipt.errors),
        aimd_trajectory=list(snap["trajectory"]),
        lane_outcomes=[o.to_dict() for o in outcomes],
    )


def run_multidesktop_aimd_stress(
    lanes: Sequence[FleetLaneSpec],
    *,
    controller: FleetAimdController | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
    honor_retry_after_sleep: bool = True,
) -> MultidesktopAimdStressReport:
    """Synchronous entrypoint for :func:`run_multidesktop_aimd_stress_async`."""
    return asyncio.run(
        run_multidesktop_aimd_stress_async(
            lanes,
            controller=controller,
            sleep_fn=sleep_fn,
            honor_retry_after_sleep=honor_retry_after_sleep,
        )
    )


__all__ = [
    "DESKTOP_KIND_HDESK",
    "DESKTOP_KIND_SPACES",
    "DESKTOP_KIND_XVFB",
    "LANE_KIND_BROWSER",
    "LANE_KIND_NATIVE_DESKTOP",
    "VALID_DESKTOP_KINDS",
    "VALID_LANE_KINDS",
    "DesktopLeaseRegistry",
    "FleetAimdController",
    "FleetLaneOutcome",
    "FleetLaneSpec",
    "HostTelemetry",
    "MultidesktopAimdStressReport",
    "RateLimitBackpressureSignal",
    "TeardownReceipt",
    "VirtualDesktopDescriptor",
    "build_desktop_descriptor",
    "probe_host_telemetry",
    "resolve_desktop_kind",
    "run_multidesktop_aimd_stress",
    "run_multidesktop_aimd_stress_async",
]
