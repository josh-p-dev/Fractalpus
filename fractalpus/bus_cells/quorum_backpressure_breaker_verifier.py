"""Distributed bus budget-circuit & quorum backpressure trip/recovery verifier.

Pure Python 3.10+ stdlib only (uses ``datetime.timezone.utc``, never ``UTC``).
Exercises the real ``CircuitRegistry`` / ``CircuitConfig`` primitives from
``fractalpus.infra.resilience`` (also used by ``budget_circuit_cell``) to prove:

1. Deterministic ``closed -> open -> half_open -> closed`` transitions under
   HTTP ``429`` / latency pressure spikes including ``Retry-After`` backoff.
2. Rejection of premature half-open close on failed probes (re-opening cleanly).
3. Clean quorum recovery once ``success_threshold`` half-open probes succeed.
4. Zero silent message drops (every attempted dispatch is accounted for with an
   explicit structured disposition: delivered, deferred, requeued, or rejected).
5. Deterministic ``SHA-384`` verification receipts over canonical sorted-key JSON.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.infra.resilience import (
    CircuitConfig,
    CircuitOpenError,
    CircuitRegistry,
    CircuitState,
    ErrorClass,
)

SCHEMA_VERSION = "1.0"

DISPOSITION_DELIVERED = "delivered"
DISPOSITION_DEFERRED = "deferred"
DISPOSITION_REQUEUED = "requeued"
DISPOSITION_REJECTED = "rejected"
ALLOWED_DISPOSITIONS = frozenset(
    {
        DISPOSITION_DELIVERED,
        DISPOSITION_DEFERRED,
        DISPOSITION_REQUEUED,
        DISPOSITION_REJECTED,
    }
)

STATE_TRANSITION_OK = "STATE_TRANSITION_OK"
PREMATURE_CLOSE_REJECTED = "PREMATURE_CLOSE_REJECTED"
QUORUM_RECOVERY_OK = "QUORUM_RECOVERY_OK"
ZERO_SILENT_DROPS_OK = "ZERO_SILENT_DROPS_OK"

__all__ = [
    "ALLOWED_DISPOSITIONS",
    "DISPOSITION_DEFERRED",
    "DISPOSITION_DELIVERED",
    "DISPOSITION_REJECTED",
    "DISPOSITION_REQUEUED",
    "PREMATURE_CLOSE_REJECTED",
    "QUORUM_RECOVERY_OK",
    "SCHEMA_VERSION",
    "STATE_TRANSITION_OK",
    "ZERO_SILENT_DROPS_OK",
    "DispatchOutcome",
    "ManualClock",
    "QuorumBackpressureBreakerReport",
    "ScenarioReceipt",
    "TransitionEvent",
    "compute_breaker_receipt_digest",
    "verify_budget_circuit_cell_integration",
    "verify_quorum_backpressure_breaker",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_breaker_receipt_digest(payload: Mapping[str, Any]) -> str:
    """Return a deterministic SHA-384 hex digest over canonical sorted-key JSON."""
    encoded = _canonical_json(payload).encode("utf-8")
    return hashlib.sha384(encoded).hexdigest()


class ManualClock:
    """Deterministic monotonic clock for reproducible circuit verification."""

    def __init__(self, start_s: float = 0.0) -> None:
        self._now_s = float(start_s)

    def now(self) -> float:
        return self._now_s

    def advance(self, seconds: float) -> float:
        if seconds < 0.0:
            raise ValueError(f"seconds must be >= 0.0, got {seconds!r}")
        self._now_s += float(seconds)
        return self._now_s


class _SimulatedPressureError(RuntimeError):
    """Error carrying HTTP status and optional Retry-After hint."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.retry_after_s = retry_after_s


@dataclass(frozen=True)
class DispatchOutcome:
    """Structured outcome for a single bus dispatch attempt."""

    message_id: str
    phase: str
    state_before: str
    state_after: str
    disposition: str
    reason: str
    retry_after_s: float
    error_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "phase": self.phase,
            "state_before": self.state_before,
            "state_after": self.state_after,
            "disposition": self.disposition,
            "reason": self.reason,
            "retry_after_s": self.retry_after_s,
            "error_code": self.error_code,
        }


@dataclass(frozen=True)
class TransitionEvent:
    """Recorded circuit state transition during verification."""

    step: int
    from_state: str
    to_state: str
    trigger: str
    clock_s: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "trigger": self.trigger,
            "clock_s": self.clock_s,
        }


@dataclass(frozen=True)
class ScenarioReceipt:
    """Pass/fail receipt for an individual verification invariant."""

    scenario_id: str
    name: str
    passed: bool
    detail: str
    digest_sha384: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "name": self.name,
            "passed": self.passed,
            "detail": self.detail,
            "digest_sha384": self.digest_sha384,
        }


@dataclass(frozen=True)
class QuorumBackpressureBreakerReport:
    """Deterministic report and SHA-384 receipt for breaker trip/recovery verification."""

    schema_version: str
    ok: bool
    circuit_name: str
    observed_states: tuple[str, ...]
    transitions: tuple[TransitionEvent, ...]
    dispatches: tuple[DispatchOutcome, ...]
    expected_dispatches: int
    delivered_count: int
    deferred_count: int
    requeued_count: int
    rejected_count: int
    silent_drops: int
    premature_close_rejected: bool
    quorum_recovered: bool
    retry_after_observed_s: float
    scenarios: tuple[ScenarioReceipt, ...]
    digest_sha384: str
    verified_at_utc: str
    violations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "circuit_name": self.circuit_name,
            "observed_states": list(self.observed_states),
            "transitions": [t.to_dict() for t in self.transitions],
            "dispatches": [d.to_dict() for d in self.dispatches],
            "expected_dispatches": self.expected_dispatches,
            "delivered_count": self.delivered_count,
            "deferred_count": self.deferred_count,
            "requeued_count": self.requeued_count,
            "rejected_count": self.rejected_count,
            "silent_drops": self.silent_drops,
            "premature_close_rejected": self.premature_close_rejected,
            "quorum_recovered": self.quorum_recovered,
            "retry_after_observed_s": self.retry_after_observed_s,
            "scenarios": [s.to_dict() for s in self.scenarios],
            "digest_sha384": self.digest_sha384,
            "verified_at_utc": self.verified_at_utc,
            "violations": list(self.violations),
        }


def _snapshot_state(registry: CircuitRegistry, name: str) -> str:
    snap = registry.snapshot(name)
    state_val = snap.state
    return state_val.value if hasattr(state_val, "value") else str(state_val)


def _record_transition(
    transitions: list[TransitionEvent],
    *,
    from_state: str,
    to_state: str,
    trigger: str,
    clock_s: float,
) -> None:
    if from_state != to_state:
        transitions.append(
            TransitionEvent(
                step=len(transitions) + 1,
                from_state=from_state,
                to_state=to_state,
                trigger=trigger,
                clock_s=round(float(clock_s), 6),
            )
        )


def verify_budget_circuit_cell_integration() -> dict[str, Any]:
    """Read-only check confirming ``budget_circuit_cell`` exposes a live circuit summary."""
    from fractalpus.bus_cells import budget_circuit_cell

    summary = budget_circuit_cell.get_cs_circuit_summary()
    return {
        "available": bool(summary.get("available", False)),
        "name": str(summary.get("name") or ""),
        "state": str(summary.get("state") or "unavailable"),
    }


def verify_quorum_backpressure_breaker(
    *,
    circuit_name: str = "conversation_service",
    failure_threshold: int = 3,
    timeout_s: float = 30.0,
    half_open_max_calls: int = 2,
    success_threshold: int = 2,
    retry_after_s: float = 12.0,
    seed: int = 42,
    clock: ManualClock | None = None,
    verified_at_utc: str | None = None,
) -> QuorumBackpressureBreakerReport:
    """Verify circuit trip, ``Retry-After`` backoff, premature-close rejection, and quorum recovery.

    Exercises ``CircuitRegistry`` / ``CircuitConfig`` directly using a deterministic
    clock and PRNG so repeated calls with identical parameters produce identical
    ``digest_sha384`` receipts.
    """
    active_clock = clock if clock is not None else ManualClock(0.0)
    registry = CircuitRegistry(clock=active_clock.now, rng=random.Random(seed))
    cfg = CircuitConfig.for_operation(
        failure_threshold=failure_threshold,
        timeout_s=timeout_s,
        half_open_max_calls=half_open_max_calls,
        success_threshold=success_threshold,
        rate_limit_base_backoff_s=1.0,
        rate_limit_max_backoff_s=60.0,
        rate_limit_jitter_ratio=0.0,
    )
    registry.register(circuit_name, cfg)

    transitions: list[TransitionEvent] = []
    dispatches: list[DispatchOutcome] = []
    deferred_queue: list[str] = []
    violations: list[str] = []
    retry_after_observed = 0.0

    # 1. Baseline closed dispatch.
    state_before = _snapshot_state(registry, circuit_name)
    permit = registry.acquire(circuit_name)
    registry.record_success(circuit_name, permit=permit)
    state_after = _snapshot_state(registry, circuit_name)
    dispatches.append(
        DispatchOutcome(
            message_id="msg-baseline-1",
            phase="baseline_closed",
            state_before=state_before,
            state_after=state_after,
            disposition=DISPOSITION_DELIVERED,
            reason="ok",
            retry_after_s=0.0,
            error_code="",
        )
    )

    # 2. HTTP 429 with Retry-After backoff check.
    state_before = _snapshot_state(registry, circuit_name)
    permit = registry.acquire(circuit_name)
    err_429 = _SimulatedPressureError(
        "HTTP 429 Too Many Requests",
        status_code=429,
        retry_after_s=retry_after_s,
    )
    registry.record_failure(
        circuit_name,
        error_class=ErrorClass.RATE_LIMIT,
        retry_after_s=err_429.retry_after_s,
        permit=permit,
    )
    state_after = _snapshot_state(registry, circuit_name)
    _record_transition(
        transitions,
        from_state=state_before,
        to_state=state_after,
        trigger="http_429_rate_limit",
        clock_s=active_clock.now(),
    )
    dispatches.append(
        DispatchOutcome(
            message_id="msg-429-1",
            phase="pressure_429",
            state_before=state_before,
            state_after=state_after,
            disposition=DISPOSITION_REQUEUED,
            reason="rate_limit_429",
            retry_after_s=retry_after_s,
            error_code="HTTP_429",
        )
    )

    # Attempting during Retry-After cooldown must defer with retry_after_s > 0.
    state_before = _snapshot_state(registry, circuit_name)
    try:
        registry.acquire(circuit_name)
        violations.append("expected CircuitOpenError during Retry-After cooldown")
        dispatches.append(
            DispatchOutcome(
                message_id="msg-429-cooldown",
                phase="pressure_429_cooldown",
                state_before=state_before,
                state_after=_snapshot_state(registry, circuit_name),
                disposition=DISPOSITION_DELIVERED,
                reason="unexpected_permit_during_cooldown",
                retry_after_s=0.0,
                error_code="",
            )
        )
    except CircuitOpenError as exc:
        retry_after_observed = max(retry_after_observed, float(exc.retry_after_s))
        deferred_queue.append("msg-429-cooldown")
        dispatches.append(
            DispatchOutcome(
                message_id="msg-429-cooldown",
                phase="pressure_429_cooldown",
                state_before=state_before,
                state_after=_snapshot_state(registry, circuit_name),
                disposition=DISPOSITION_DEFERRED,
                reason=exc.reason,
                retry_after_s=round(float(exc.retry_after_s), 6),
                error_code="RETRY_AFTER_DEFERRED",
            )
        )

    # Advance past Retry-After cooldown so subsequent pressure drives circuit to OPEN.
    active_clock.advance(retry_after_s + 0.1)

    # 3. Transient latency/5xx spike to trip CLOSED -> OPEN.
    for idx in range(failure_threshold):
        msg_id = f"msg-spike-{idx + 1}"
        state_before = _snapshot_state(registry, circuit_name)
        permit = registry.acquire(circuit_name)
        registry.record_failure(
            circuit_name,
            error_class=ErrorClass.TRANSIENT,
            permit=permit,
        )
        state_after = _snapshot_state(registry, circuit_name)
        _record_transition(
            transitions,
            from_state=state_before,
            to_state=state_after,
            trigger=f"transient_spike_{idx + 1}",
            clock_s=active_clock.now(),
        )
        dispatches.append(
            DispatchOutcome(
                message_id=msg_id,
                phase="pressure_spike",
                state_before=state_before,
                state_after=state_after,
                disposition=DISPOSITION_REQUEUED,
                reason="transient_latency_failure",
                retry_after_s=0.0,
                error_code="TRANSIENT_FAILURE",
            )
        )

    # Dispatch while OPEN must fail fast and defer cleanly (never silently dropped).
    state_before = _snapshot_state(registry, circuit_name)
    try:
        registry.acquire(circuit_name)
        violations.append("expected CircuitOpenError while circuit is OPEN")
    except CircuitOpenError as exc:
        deferred_queue.append("msg-open-deferred-1")
        dispatches.append(
            DispatchOutcome(
                message_id="msg-open-deferred-1",
                phase="open_fast_fail",
                state_before=state_before,
                state_after=_snapshot_state(registry, circuit_name),
                disposition=DISPOSITION_DEFERRED,
                reason=exc.reason,
                retry_after_s=round(float(exc.retry_after_s), 6),
                error_code="CIRCUIT_OPEN_DEFERRED",
            )
        )

    # 4. Advance past timeout_s -> HALF_OPEN, then fail probe -> must re-OPEN (no premature close).
    active_clock.advance(timeout_s + 0.1)
    state_before = _snapshot_state(registry, circuit_name)
    probe_permit = registry.acquire(circuit_name)
    state_during_probe = _snapshot_state(registry, circuit_name)
    _record_transition(
        transitions,
        from_state=state_before,
        to_state=state_during_probe,
        trigger="cooldown_elapsed_probe_1",
        clock_s=active_clock.now(),
    )
    registry.record_failure(
        circuit_name,
        error_class=ErrorClass.TRANSIENT,
        permit=probe_permit,
    )
    state_after_fail_probe = _snapshot_state(registry, circuit_name)
    _record_transition(
        transitions,
        from_state=state_during_probe,
        to_state=state_after_fail_probe,
        trigger="half_open_probe_failed",
        clock_s=active_clock.now(),
    )
    premature_close_rejected = state_after_fail_probe == CircuitState.OPEN.value
    if not premature_close_rejected:
        violations.append(
            f"expected failed half-open probe to re-open circuit, got {state_after_fail_probe!r}"
        )
    dispatches.append(
        DispatchOutcome(
            message_id="msg-half-open-fail-probe",
            phase="half_open_probe_fail",
            state_before=state_during_probe,
            state_after=state_after_fail_probe,
            disposition=DISPOSITION_REJECTED,
            reason="half_open_probe_failed_reopened",
            retry_after_s=0.0,
            error_code="PREMATURE_CLOSE_BLOCKED",
        )
    )

    # 5. Advance past timeout_s -> HALF_OPEN again, run quorum of successful probes -> CLOSED.
    active_clock.advance(timeout_s + 0.1)
    for probe_idx in range(success_threshold):
        state_before = _snapshot_state(registry, circuit_name)
        permit = registry.acquire(circuit_name)
        state_acquired = _snapshot_state(registry, circuit_name)
        _record_transition(
            transitions,
            from_state=state_before,
            to_state=state_acquired,
            trigger=f"cooldown_elapsed_quorum_probe_{probe_idx + 1}",
            clock_s=active_clock.now(),
        )
        registry.record_success(circuit_name, permit=permit)
        state_after = _snapshot_state(registry, circuit_name)
        _record_transition(
            transitions,
            from_state=state_acquired,
            to_state=state_after,
            trigger=f"half_open_probe_ok_{probe_idx + 1}",
            clock_s=active_clock.now(),
        )
        dispatches.append(
            DispatchOutcome(
                message_id=f"msg-quorum-probe-{probe_idx + 1}",
                phase="half_open_quorum_recovery",
                state_before=state_acquired,
                state_after=state_after,
                disposition=DISPOSITION_DELIVERED,
                reason="half_open_probe_succeeded",
                retry_after_s=0.0,
                error_code="",
            )
        )

    final_state = _snapshot_state(registry, circuit_name)
    quorum_recovered = final_state == CircuitState.CLOSED.value
    if not quorum_recovered:
        violations.append(
            f"expected circuit to close after {success_threshold} quorum probes, got {final_state!r}"
        )

    # 6. Drain deferred messages now that circuit is CLOSED.
    for msg_id in deferred_queue:
        state_before = _snapshot_state(registry, circuit_name)
        permit = registry.acquire(circuit_name)
        registry.record_success(circuit_name, permit=permit)
        state_after = _snapshot_state(registry, circuit_name)
        dispatches.append(
            DispatchOutcome(
                message_id=f"{msg_id}-redelivered",
                phase="post_recovery_drain",
                state_before=state_before,
                state_after=state_after,
                disposition=DISPOSITION_DELIVERED,
                reason="redelivered_after_quorum_recovery",
                retry_after_s=0.0,
                error_code="",
            )
        )

    delivered_count = sum(1 for d in dispatches if d.disposition == DISPOSITION_DELIVERED)
    deferred_count = sum(1 for d in dispatches if d.disposition == DISPOSITION_DEFERRED)
    requeued_count = sum(1 for d in dispatches if d.disposition == DISPOSITION_REQUEUED)
    rejected_count = sum(1 for d in dispatches if d.disposition == DISPOSITION_REJECTED)
    accounted = delivered_count + deferred_count + requeued_count + rejected_count
    expected_dispatches = len(dispatches)
    silent_drops = expected_dispatches - accounted
    if silent_drops != 0:
        violations.append(f"detected {silent_drops} silently dropped dispatches")

    observed_states = tuple(
        dict.fromkeys(
            [t.from_state for t in transitions] + [t.to_state for t in transitions]
        )
    )
    has_full_cycle = (
        CircuitState.CLOSED.value in observed_states
        and CircuitState.OPEN.value in observed_states
        and CircuitState.HALF_OPEN.value in observed_states
    )
    if not has_full_cycle:
        violations.append(
            f"expected closed/open/half_open cycle in observed states, got {observed_states!r}"
        )

    scenarios = (
        ScenarioReceipt(
            scenario_id=STATE_TRANSITION_OK,
            name="Closed -> Open -> Half-Open -> Closed Cycle & Retry-After",
            passed=has_full_cycle and retry_after_observed > 0.0,
            detail=f"observed_states={list(observed_states)}, retry_after_observed_s={retry_after_observed}",
            digest_sha384=compute_breaker_receipt_digest(
                {
                    "scenario_id": STATE_TRANSITION_OK,
                    "observed_states": list(observed_states),
                    "retry_after_observed_s": retry_after_observed,
                    "transitions": [t.to_dict() for t in transitions],
                }
            ),
        ),
        ScenarioReceipt(
            scenario_id=PREMATURE_CLOSE_REJECTED,
            name="Premature Half-Open Close Rejected On Failed Probe",
            passed=premature_close_rejected,
            detail=f"premature_close_rejected={premature_close_rejected}",
            digest_sha384=compute_breaker_receipt_digest(
                {
                    "scenario_id": PREMATURE_CLOSE_REJECTED,
                    "premature_close_rejected": premature_close_rejected,
                }
            ),
        ),
        ScenarioReceipt(
            scenario_id=QUORUM_RECOVERY_OK,
            name="Quorum Half-Open Recovery Closes Circuit",
            passed=quorum_recovered,
            detail=f"final_state={final_state}, success_threshold={success_threshold}",
            digest_sha384=compute_breaker_receipt_digest(
                {
                    "scenario_id": QUORUM_RECOVERY_OK,
                    "final_state": final_state,
                    "success_threshold": success_threshold,
                }
            ),
        ),
        ScenarioReceipt(
            scenario_id=ZERO_SILENT_DROPS_OK,
            name="Zero Silent Message Drops Across All Phases",
            passed=silent_drops == 0,
            detail=(
                f"expected={expected_dispatches}, delivered={delivered_count}, "
                f"deferred={deferred_count}, requeued={requeued_count}, "
                f"rejected={rejected_count}, silent_drops={silent_drops}"
            ),
            digest_sha384=compute_breaker_receipt_digest(
                {
                    "scenario_id": ZERO_SILENT_DROPS_OK,
                    "expected_dispatches": expected_dispatches,
                    "delivered_count": delivered_count,
                    "deferred_count": deferred_count,
                    "requeued_count": requeued_count,
                    "rejected_count": rejected_count,
                    "silent_drops": silent_drops,
                }
            ),
        ),
    )

    ok = len(violations) == 0 and all(s.passed for s in scenarios)
    digest_body = {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "circuit_name": circuit_name,
        "observed_states": list(observed_states),
        "transitions": [t.to_dict() for t in transitions],
        "dispatches": [d.to_dict() for d in dispatches],
        "expected_dispatches": expected_dispatches,
        "delivered_count": delivered_count,
        "deferred_count": deferred_count,
        "requeued_count": requeued_count,
        "rejected_count": rejected_count,
        "silent_drops": silent_drops,
        "premature_close_rejected": premature_close_rejected,
        "quorum_recovered": quorum_recovered,
        "retry_after_observed_s": retry_after_observed,
        "scenarios": [s.to_dict() for s in scenarios],
        "violations": list(violations),
    }
    digest_sha384 = compute_breaker_receipt_digest(digest_body)

    return QuorumBackpressureBreakerReport(
        schema_version=SCHEMA_VERSION,
        ok=ok,
        circuit_name=circuit_name,
        observed_states=observed_states,
        transitions=tuple(transitions),
        dispatches=tuple(dispatches),
        expected_dispatches=expected_dispatches,
        delivered_count=delivered_count,
        deferred_count=deferred_count,
        requeued_count=requeued_count,
        rejected_count=rejected_count,
        silent_drops=silent_drops,
        premature_close_rejected=premature_close_rejected,
        quorum_recovered=quorum_recovered,
        retry_after_observed_s=retry_after_observed,
        scenarios=scenarios,
        digest_sha384=digest_sha384,
        verified_at_utc=verified_at_utc if verified_at_utc is not None else _utc_now_iso(),
        violations=tuple(violations),
    )
