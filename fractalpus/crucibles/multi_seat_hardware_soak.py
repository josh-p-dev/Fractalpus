"""Multi-seat hardware soak harness: hollowing checks, backpressure, leaks, and latency."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fractalpus.crucibles.multi_seat_real_computer_crucible import (
    SeatLease,
    resolve_evidence_kind,
    utc_now_iso,
)

HARDWARE_INPUT_KINDS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_combo",
        "key_type",
    }
)

HOLLOWING_SIGNATURES: tuple[tuple[str, str], ...] = (
    ("blender_background", "blender --background"),
    ("bpy_import", "bpy"),
    ("fluidsynth_cli", "fluidsynth"),
    ("reaper_renderproject", "reaper -renderproject"),
    ("cdp_runtime_evaluate", "runtime.evaluate"),
    ("win32_wm_settext", "wm_settext"),
    ("shell_curl", "curl "),
    ("python_urllib", "urllib"),
    ("shell_wget", "wget "),
    ("python_requests_get", "requests.get"),
    ("python_requests_post", "requests.post"),
)

DEFAULT_LATENCY_P95_BUDGET_MS: float = 250.0
DEFAULT_HANDLE_LEAK_TOLERANCE: int = 0
DEFAULT_PROCESS_LEAK_TOLERANCE: int = 0


@dataclass(frozen=True)
class HardwareAction:
    """Single hardware-level input action targeting a seat window."""

    action_id: str
    seat_id: str
    kind: str
    target_window: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    raw_command: str = ""
    observed_focus_owner: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "seat_id": self.seat_id,
            "kind": self.kind,
            "target_window": self.target_window,
            "payload": dict(self.payload),
            "raw_command": self.raw_command,
            "observed_focus_owner": self.observed_focus_owner,
        }


@dataclass(frozen=True)
class SeatResourceSnapshot:
    """Handle and child-process counts captured for a seat at a point in time."""

    seat_id: str
    handle_count: int
    child_process_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "handle_count": self.handle_count,
            "child_process_count": self.child_process_count,
        }


@dataclass(frozen=True)
class BackpressureSignal:
    """Real telemetry signal used to decide whether to defer execution."""

    ram_load_pct: float = 0.0
    cpu_load_pct: float = 0.0
    latency_ms: float = 0.0
    http_status: int | None = None
    retry_after_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ram_load_pct": self.ram_load_pct,
            "cpu_load_pct": self.cpu_load_pct,
            "latency_ms": self.latency_ms,
            "http_status": self.http_status,
            "retry_after_seconds": self.retry_after_seconds,
        }


@dataclass(frozen=True)
class ActionReplayResult:
    """Outcome of replaying or evaluating a single hardware action."""

    action_id: str
    seat_id: str
    kind: str
    accepted: bool
    deferred: bool
    hollowing_rejected: bool
    focus_theft_detected: bool
    latency_ms: float
    reason: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "seat_id": self.seat_id,
            "kind": self.kind,
            "accepted": self.accepted,
            "deferred": self.deferred,
            "hollowing_rejected": self.hollowing_rejected,
            "focus_theft_detected": self.focus_theft_detected,
            "latency_ms": self.latency_ms,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True)
class LatencySummary:
    """Distribution summary for observed action latencies in milliseconds."""

    count: int
    mean_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    budget_ms: float
    within_budget: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean_ms": self.mean_ms,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "max_ms": self.max_ms,
            "budget_ms": self.budget_ms,
            "within_budget": self.within_budget,
        }


@dataclass(frozen=True)
class ResourceLeakFinding:
    """Before/after handle and child-process delta for a single seat."""

    seat_id: str
    handle_delta: int
    process_delta: int
    handle_leak: bool
    process_leak: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "handle_delta": self.handle_delta,
            "process_delta": self.process_delta,
            "handle_leak": self.handle_leak,
            "process_leak": self.process_leak,
        }


@dataclass(frozen=True)
class FocusTheftEvent:
    """Recorded mismatch between leased and observed focus owner."""

    action_id: str
    seat_id: str
    leased_focus_owner: str
    observed_focus_owner: str
    detected_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "seat_id": self.seat_id,
            "leased_focus_owner": self.leased_focus_owner,
            "observed_focus_owner": self.observed_focus_owner,
            "detected_utc": self.detected_utc,
        }


@dataclass(frozen=True)
class SoakReceipt:
    """Structured receipt emitted by a multi-seat hardware soak run."""

    ok: bool
    evidence_kind: str
    seat_count: int
    action_count: int
    accepted_count: int
    deferred_count: int
    hollowing_rejections: int
    focus_theft_events: tuple[FocusTheftEvent, ...]
    leak_findings: tuple[ResourceLeakFinding, ...]
    latency: LatencySummary
    action_results: tuple[ActionReplayResult, ...]
    zero_hollowing_verified: bool
    backpressure_triggered: bool
    completed_utc: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "evidence_kind": self.evidence_kind,
            "seat_count": self.seat_count,
            "action_count": self.action_count,
            "accepted_count": self.accepted_count,
            "deferred_count": self.deferred_count,
            "hollowing_rejections": self.hollowing_rejections,
            "focus_theft_events": [ev.to_dict() for ev in self.focus_theft_events],
            "leak_findings": [f.to_dict() for f in self.leak_findings],
            "latency": self.latency.to_dict(),
            "action_results": [r.to_dict() for r in self.action_results],
            "zero_hollowing_verified": self.zero_hollowing_verified,
            "backpressure_triggered": self.backpressure_triggered,
            "completed_utc": self.completed_utc,
            "detail": self.detail,
        }


def _iter_payload_strings(payload: Mapping[str, Any]) -> list[str]:
    """Extract all string values from a payload mapping (recursively)."""
    strings: list[str] = []
    for value in payload.values():
        if isinstance(value, str):
            strings.append(value)
        elif isinstance(value, Mapping):
            strings.extend(_iter_payload_strings(value))
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str):
                    strings.append(item)
                elif isinstance(item, Mapping):
                    strings.extend(_iter_payload_strings(item))
    return strings


def detect_hollowing_signature(action: HardwareAction) -> str | None:
    """Return the matched hollowing signature name if a banned shortcut is found."""
    candidates = [action.raw_command, action.kind, *_iter_payload_strings(action.payload)]
    lowered = [text.lower() for text in candidates if text]
    for sig_name, needle in HOLLOWING_SIGNATURES:
        needle_lower = needle.lower()
        if any(needle_lower in text for text in lowered):
            return sig_name
    return None


def evaluate_backpressure(
    signal: BackpressureSignal,
    *,
    ram_high_pct: float = 85.0,
    cpu_high_pct: float = 90.0,
    latency_high_ms: float = 250.0,
) -> tuple[bool, str]:
    """Evaluate real system/upstream backpressure telemetry and decide whether to defer."""
    if signal.http_status == 429:
        return True, "backpressure_http_429"
    if signal.retry_after_seconds is not None and signal.retry_after_seconds > 0:
        return True, "backpressure_retry_after"
    if signal.ram_load_pct >= ram_high_pct:
        return True, "backpressure_high_ram"
    if signal.cpu_load_pct >= cpu_high_pct:
        return True, "backpressure_high_cpu"
    if signal.latency_ms >= latency_high_ms:
        return True, "backpressure_high_latency"
    return False, "ok"


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    """Compute a linear-interpolation percentile on a non-empty sorted sequence."""
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return float(sorted_values[low])
    weight = rank - low
    return float(sorted_values[low] + (sorted_values[high] - sorted_values[low]) * weight)


def compute_latency_summary(
    samples_ms: Sequence[float],
    *,
    p95_budget_ms: float = DEFAULT_LATENCY_P95_BUDGET_MS,
) -> LatencySummary:
    """Summarize latency samples and evaluate p95 against the budget."""
    if not samples_ms:
        return LatencySummary(
            count=0,
            mean_ms=0.0,
            p50_ms=0.0,
            p95_ms=0.0,
            p99_ms=0.0,
            max_ms=0.0,
            budget_ms=p95_budget_ms,
            within_budget=True,
        )
    ordered = sorted(float(v) for v in samples_ms)
    count = len(ordered)
    mean_ms = sum(ordered) / count
    p50_ms = _percentile(ordered, 50.0)
    p95_ms = _percentile(ordered, 95.0)
    p99_ms = _percentile(ordered, 99.0)
    max_ms = ordered[-1]
    return LatencySummary(
        count=count,
        mean_ms=round(mean_ms, 3),
        p50_ms=round(p50_ms, 3),
        p95_ms=round(p95_ms, 3),
        p99_ms=round(p99_ms, 3),
        max_ms=round(max_ms, 3),
        budget_ms=p95_budget_ms,
        within_budget=p95_ms <= p95_budget_ms,
    )


def detect_resource_leaks(
    before: Sequence[SeatResourceSnapshot],
    after: Sequence[SeatResourceSnapshot],
    *,
    handle_tolerance: int = DEFAULT_HANDLE_LEAK_TOLERANCE,
    process_tolerance: int = DEFAULT_PROCESS_LEAK_TOLERANCE,
) -> tuple[ResourceLeakFinding, ...]:
    """Compare before/after seat snapshots to detect handle or child-process leaks."""
    before_by_seat = {snap.seat_id: snap for snap in before}
    after_by_seat = {snap.seat_id: snap for snap in after}
    findings: list[ResourceLeakFinding] = []
    for seat_id in sorted(before_by_seat.keys() & after_by_seat.keys()):
        b = before_by_seat[seat_id]
        a = after_by_seat[seat_id]
        handle_delta = a.handle_count - b.handle_count
        process_delta = a.child_process_count - b.child_process_count
        findings.append(
            ResourceLeakFinding(
                seat_id=seat_id,
                handle_delta=handle_delta,
                process_delta=process_delta,
                handle_leak=handle_delta > handle_tolerance,
                process_leak=process_delta > process_tolerance,
            )
        )
    return tuple(findings)


def run_multi_seat_hardware_soak(
    seats: Sequence[SeatLease],
    actions: Sequence[HardwareAction],
    *,
    before_snapshots: Sequence[SeatResourceSnapshot] = (),
    after_snapshots: Sequence[SeatResourceSnapshot] = (),
    backpressure_signals: Sequence[BackpressureSignal] = (),
    action_executor: Callable[[HardwareAction], float] | None = None,
    p95_budget_ms: float = DEFAULT_LATENCY_P95_BUDGET_MS,
    handle_tolerance: int = DEFAULT_HANDLE_LEAK_TOLERANCE,
    process_tolerance: int = DEFAULT_PROCESS_LEAK_TOLERANCE,
    simulated: bool = True,
    live_hardware_verified: bool = False,
) -> SoakReceipt:
    """Replay hardware actions across seats and verify isolation, leaks, and latency."""
    seats_by_id = {lease.seat_id: lease for lease in seats}
    results: list[ActionReplayResult] = []
    focus_theft_events: list[FocusTheftEvent] = []
    latencies: list[float] = []
    accepted_count = 0
    deferred_count = 0
    hollowing_rejections = 0
    backpressure_triggered = False

    for idx, action in enumerate(actions):
        now = utc_now_iso()

        # 1. Check hollowing signature first.
        sig = detect_hollowing_signature(action)
        if sig is not None:
            hollowing_rejections += 1
            results.append(
                ActionReplayResult(
                    action_id=action.action_id,
                    seat_id=action.seat_id,
                    kind=action.kind,
                    accepted=False,
                    deferred=False,
                    hollowing_rejected=True,
                    focus_theft_detected=False,
                    latency_ms=0.0,
                    reason=f"hollowing_rejected:{sig}",
                    timestamp_utc=now,
                )
            )
            continue

        # 2. Check hardware input kind allowlist.
        if action.kind not in HARDWARE_INPUT_KINDS:
            results.append(
                ActionReplayResult(
                    action_id=action.action_id,
                    seat_id=action.seat_id,
                    kind=action.kind,
                    accepted=False,
                    deferred=False,
                    hollowing_rejected=False,
                    focus_theft_detected=False,
                    latency_ms=0.0,
                    reason=f"unsupported_input_kind:{action.kind}",
                    timestamp_utc=now,
                )
            )
            continue

        # 3. Check backpressure signal paired by index if available.
        if idx < len(backpressure_signals):
            should_defer, bp_reason = evaluate_backpressure(backpressure_signals[idx])
            if should_defer:
                backpressure_triggered = True
                deferred_count += 1
                results.append(
                    ActionReplayResult(
                        action_id=action.action_id,
                        seat_id=action.seat_id,
                        kind=action.kind,
                        accepted=False,
                        deferred=True,
                        hollowing_rejected=False,
                        focus_theft_detected=False,
                        latency_ms=0.0,
                        reason=bp_reason,
                        timestamp_utc=now,
                    )
                )
                continue

        # 4. Check focus theft against leased focus owner.
        focus_theft = False
        lease = seats_by_id.get(action.seat_id)
        if (
            action.observed_focus_owner is not None
            and lease is not None
            and action.observed_focus_owner != lease.focus_owner
        ):
            focus_theft = True
            focus_theft_events.append(
                FocusTheftEvent(
                    action_id=action.action_id,
                    seat_id=action.seat_id,
                    leased_focus_owner=lease.focus_owner,
                    observed_focus_owner=action.observed_focus_owner,
                    detected_utc=now,
                )
            )

        # 5. Execute action (or measure noop).
        if action_executor is not None:
            latency_ms = float(action_executor(action))
        else:
            start = time.perf_counter()
            latency_ms = (time.perf_counter() - start) * 1000.0

        latencies.append(latency_ms)
        accepted_count += 1
        results.append(
            ActionReplayResult(
                action_id=action.action_id,
                seat_id=action.seat_id,
                kind=action.kind,
                accepted=True,
                deferred=False,
                hollowing_rejected=False,
                focus_theft_detected=focus_theft,
                latency_ms=round(latency_ms, 3),
                reason="focus_theft_detected" if focus_theft else "executed",
                timestamp_utc=now,
            )
        )

    latency_summary = compute_latency_summary(latencies, p95_budget_ms=p95_budget_ms)
    leak_findings = detect_resource_leaks(
        before_snapshots,
        after_snapshots,
        handle_tolerance=handle_tolerance,
        process_tolerance=process_tolerance,
    )
    zero_hollowing_verified = hollowing_rejections == 0
    ok = (
        zero_hollowing_verified
        and not focus_theft_events
        and not any(f.handle_leak or f.process_leak for f in leak_findings)
        and latency_summary.within_budget
        and all(r.accepted or r.deferred for r in results)
    )
    evidence_kind = resolve_evidence_kind(
        simulated=simulated,
        live_hardware_verified=live_hardware_verified,
    )
    detail = (
        f"seats={len(seats)} actions={len(actions)} accepted={accepted_count} "
        f"deferred={deferred_count} hollowing_rejections={hollowing_rejections} "
        f"focus_theft={len(focus_theft_events)} leaks={sum(1 for f in leak_findings if f.handle_leak or f.process_leak)} "
        f"p95_ms={latency_summary.p95_ms} evidence_kind={evidence_kind}"
    )
    return SoakReceipt(
        ok=ok,
        evidence_kind=evidence_kind,
        seat_count=len(seats),
        action_count=len(actions),
        accepted_count=accepted_count,
        deferred_count=deferred_count,
        hollowing_rejections=hollowing_rejections,
        focus_theft_events=tuple(focus_theft_events),
        leak_findings=leak_findings,
        latency=latency_summary,
        action_results=tuple(results),
        zero_hollowing_verified=zero_hollowing_verified,
        backpressure_triggered=backpressure_triggered,
        completed_utc=utc_now_iso(),
        detail=detail,
    )
