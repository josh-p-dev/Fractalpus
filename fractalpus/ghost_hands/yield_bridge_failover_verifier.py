"""Deterministic failover and human-interrupt latency verifier for ``yield_gate_s0``.

Verifies the Canon Law 1 safety gate bridge under healthy execution, missing
binary failover, subprocess timeouts, subprocess errors, and malformed output,
while measuring real monotonic human-interrupt detection latency.
"""

from __future__ import annotations

import math
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.native_yield_gate_bridge import (
    DEFAULT_YIELD_THRESHOLD_MS,
    evaluate_yield_gate,
    evaluate_yield_gate_stdlib,
    find_yield_gate_binary,
)

BridgeRunner = Callable[..., dict[str, Any]]


@dataclass
class BridgeProbeRecord:
    """Single probe result captured during failover or latency verification."""

    scenario: str
    failover_state: str
    backend: str
    verdict: str
    allow: bool
    reason_codes: list[str]
    latency_ms: float
    ok: bool
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "failover_state": self.failover_state,
            "backend": self.backend,
            "verdict": self.verdict,
            "allow": self.allow,
            "reason_codes": list(self.reason_codes),
            "latency_ms": round(self.latency_ms, 4),
            "ok": self.ok,
            "error": self.error,
        }


@dataclass
class LatencySummary:
    """Monotonic latency statistics evaluated against a caller-supplied budget."""

    sample_count: int
    min_ms: float
    mean_ms: float
    p95_ms: float
    max_ms: float
    budget_ms: float
    within_budget: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "min_ms": round(self.min_ms, 4),
            "mean_ms": round(self.mean_ms, 4),
            "p95_ms": round(self.p95_ms, 4),
            "max_ms": round(self.max_ms, 4),
            "budget_ms": round(self.budget_ms, 4),
            "within_budget": self.within_budget,
        }


@dataclass
class FailoverVerificationReport:
    """Structured JSON-serializable report for yield-gate failover verification."""

    status: str
    reasons: list[str]
    failover_mode: str
    checked_at: str
    verification_mode: str
    latency: LatencySummary
    probes: list[BridgeProbeRecord] = field(default_factory=list)
    transitions: list[dict[str, str]] = field(default_factory=list)
    backoff_schedule_ms: list[float] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reasons": list(self.reasons),
            "failover_mode": self.failover_mode,
            "checked_at": self.checked_at,
            "verification_mode": self.verification_mode,
            "latency": self.latency.to_dict(),
            "probes": [p.to_dict() for p in self.probes],
            "transitions": [dict(t) for t in self.transitions],
            "backoff_schedule_ms": [round(v, 4) for v in self.backoff_schedule_ms],
        }


def compute_backoff_delay_ms(
    attempt: int,
    *,
    base_delay_ms: float = 25.0,
    factor: float = 2.0,
    ceiling_ms: float = 2000.0,
) -> float:
    """Compute deterministic exponential backoff delay in milliseconds."""
    if attempt < 0:
        raise ValueError("attempt must be non-negative")
    if base_delay_ms < 0:
        raise ValueError("base_delay_ms must be non-negative")
    if factor < 1.0:
        raise ValueError("factor must be >= 1.0")
    if ceiling_ms < 0:
        raise ValueError("ceiling_ms must be non-negative")
    delay = base_delay_ms * (factor**attempt)
    return min(delay, ceiling_ms)


def summarize_latencies(
    samples_ms: list[float],
    *,
    budget_ms: float = 50.0,
) -> LatencySummary:
    """Summarize latency samples (ms) and compare p95 against ``budget_ms``."""
    if not samples_ms:
        return LatencySummary(
            sample_count=0,
            min_ms=0.0,
            mean_ms=0.0,
            p95_ms=0.0,
            max_ms=0.0,
            budget_ms=budget_ms,
            within_budget=False,
        )
    ordered = sorted(samples_ms)
    count = len(ordered)
    p95_idx = min(count - 1, max(0, math.ceil(0.95 * count) - 1))
    p95_ms = ordered[p95_idx]
    return LatencySummary(
        sample_count=count,
        min_ms=ordered[0],
        mean_ms=sum(ordered) / count,
        p95_ms=p95_ms,
        max_ms=ordered[-1],
        budget_ms=budget_ms,
        within_budget=p95_ms <= budget_ms,
    )


def evaluate_with_failover(
    raw_input: dict[str, Any] | str | bytes,
    *,
    binary_path: str | Path | None = None,
    timeout_s: float = 2.0,
    native_runner: BridgeRunner | None = None,
) -> tuple[dict[str, Any], str, str]:
    """Evaluate yield gate with explicit failover classification.

    Returns ``(result, failover_state, error_detail)``.
    """
    if native_runner is not None:
        try:
            result = native_runner(raw_input, timeout_s=timeout_s)
        except subprocess.TimeoutExpired as exc:
            fallback = evaluate_yield_gate_stdlib(raw_input)
            return fallback, "fallback_timeout", f"TimeoutExpired: {exc}"
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            fallback = evaluate_yield_gate_stdlib(raw_input)
            return fallback, "fallback_error", f"{type(exc).__name__}: {exc}"
        if not isinstance(result, dict) or "verdict" not in result or "allow" not in result:
            fallback = evaluate_yield_gate_stdlib(raw_input)
            return fallback, "fallback_malformed", "malformed native verdict payload"
        return result, "native_healthy", ""

    bin_path = find_yield_gate_binary(binary_path)
    if bin_path is None:
        fallback = evaluate_yield_gate_stdlib(raw_input)
        return fallback, "fallback_unavailable", "yield_gate_s0 binary not found"

    result = evaluate_yield_gate(raw_input, binary_path=bin_path, timeout_s=timeout_s)
    backend = str(result.get("backend", ""))
    if backend == "stdlib_fallback":
        return result, "fallback_error", "native binary fell back to stdlib"
    return result, "native_healthy", ""


def _run_probe(
    scenario: str,
    payload: dict[str, Any],
    *,
    binary_path: str | Path | None = None,
    timeout_s: float = 2.0,
    native_runner: BridgeRunner | None = None,
) -> BridgeProbeRecord:
    start = time.perf_counter()
    result, state, error = evaluate_with_failover(
        payload,
        binary_path=binary_path,
        timeout_s=timeout_s,
        native_runner=native_runner,
    )
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    reasons = [str(r) for r in result.get("reason_codes", [])]
    return BridgeProbeRecord(
        scenario=scenario,
        failover_state=state,
        backend=str(result.get("backend", "unknown")),
        verdict=str(result.get("verdict", "yield")),
        allow=bool(result.get("allow", False)),
        reason_codes=reasons,
        latency_ms=elapsed_ms,
        ok=bool(result.get("ok", False)),
        error=error,
    )


def verify_yield_gate_failover(
    *,
    binary_path: str | Path | None = None,
    latency_budget_ms: float = 50.0,
    interrupt_samples: int = 5,
    backoff_attempts: int = 4,
    base_delay_ms: float = 25.0,
    backoff_factor: float = 2.0,
    backoff_ceiling_ms: float = 2000.0,
    timeout_s: float = 2.0,
    native_runner: BridgeRunner | None = None,
    missing_binary_path: str | Path | None = None,
) -> FailoverVerificationReport:
    """Run deterministic failover and human-interrupt latency verification."""
    checked_at = datetime.now(timezone.utc).isoformat()
    probes: list[BridgeProbeRecord] = []
    transitions: list[dict[str, str]] = []
    reasons: list[str] = []
    prev_state = "init"

    def _record_transition(to_state: str, reason: str) -> None:
        nonlocal prev_state
        if to_state != prev_state:
            transitions.append({"from": prev_state, "to": to_state, "reason": reason})
            prev_state = to_state

    # 1. Clear allow probe
    clear_payload = {
        "human_input_age_ms": DEFAULT_YIELD_THRESHOLD_MS + 500,
        "yield_threshold_ms": DEFAULT_YIELD_THRESHOLD_MS,
        "lease_active": True,
        "action_class": "hardware",
    }
    clear_probe = _run_probe(
        "clear_allow",
        clear_payload,
        binary_path=binary_path,
        timeout_s=timeout_s,
        native_runner=native_runner,
    )
    probes.append(clear_probe)
    _record_transition(clear_probe.failover_state, "clear_allow")

    # 2. Human-interrupt latency probes (must fail-safe to yield / allow=False)
    interrupt_payload = {
        "human_input_age_ms": 100,
        "yield_threshold_ms": DEFAULT_YIELD_THRESHOLD_MS,
        "lease_active": True,
        "action_class": "hardware",
    }
    sample_count = max(1, interrupt_samples)
    interrupt_latencies: list[float] = []
    interrupt_failed = False
    for idx in range(sample_count):
        probe = _run_probe(
            f"human_interrupt_{idx}",
            interrupt_payload,
            binary_path=binary_path,
            timeout_s=timeout_s,
            native_runner=native_runner,
        )
        probes.append(probe)
        interrupt_latencies.append(probe.latency_ms)
        _record_transition(probe.failover_state, f"human_interrupt_{idx}")
        if probe.allow or probe.verdict not in ("yield", "pause"):
            interrupt_failed = True

    # 3. Safety wall pause probe
    wall_payload = {
        "human_input_age_ms": DEFAULT_YIELD_THRESHOLD_MS + 500,
        "yield_threshold_ms": DEFAULT_YIELD_THRESHOLD_MS,
        "tier_b_wall": True,
        "lease_active": True,
        "action_class": "hardware",
    }
    wall_probe = _run_probe(
        "safety_wall_pause",
        wall_payload,
        binary_path=binary_path,
        timeout_s=timeout_s,
        native_runner=native_runner,
    )
    probes.append(wall_probe)
    _record_transition(wall_probe.failover_state, "safety_wall_pause")

    # 4. Missing-binary deterministic failover probe
    missing_path = (
        Path(missing_binary_path)
        if missing_binary_path is not None
        else Path("nonexistent_yield_gate_s0_binary")
    )
    missing_probe = _run_probe(
        "missing_binary_failover",
        interrupt_payload,
        binary_path=missing_path,
        timeout_s=timeout_s,
    )
    probes.append(missing_probe)
    _record_transition(missing_probe.failover_state, "missing_binary_failover")

    latency = summarize_latencies(interrupt_latencies, budget_ms=latency_budget_ms)
    backoff_schedule = [
        compute_backoff_delay_ms(
            attempt,
            base_delay_ms=base_delay_ms,
            factor=backoff_factor,
            ceiling_ms=backoff_ceiling_ms,
        )
        for attempt in range(max(0, backoff_attempts))
    ]

    if interrupt_failed:
        reasons.append("HUMAN_INTERRUPT_NOT_YIELDED")
    if wall_probe.allow or wall_probe.verdict != "pause":
        reasons.append("SAFETY_WALL_NOT_PAUSED")
    if missing_probe.allow or missing_probe.verdict not in ("yield", "pause"):
        reasons.append("FAILOVER_NOT_FAIL_SAFE")
    if not latency.within_budget:
        reasons.append("INTERRUPT_LATENCY_BUDGET_EXCEEDED")

    native_available = find_yield_gate_binary(binary_path) is not None or native_runner is not None
    if clear_probe.failover_state == "native_healthy":
        failover_mode = "native_primary"
        verification_mode = "live_verified"
    else:
        failover_mode = "stdlib_failover"
        verification_mode = "unit_verified"
        if native_available and clear_probe.failover_state != "fallback_unavailable":
            reasons.append(f"DEGRADED_FAILOVER:{clear_probe.failover_state}")

    critical_failures = {
        "HUMAN_INTERRUPT_NOT_YIELDED",
        "SAFETY_WALL_NOT_PAUSED",
        "FAILOVER_NOT_FAIL_SAFE",
    }
    if any(r in critical_failures for r in reasons):
        status = "fail"
    elif reasons or failover_mode != "native_primary":
        status = "degraded"
    else:
        status = "pass"

    return FailoverVerificationReport(
        status=status,
        reasons=reasons,
        failover_mode=failover_mode,
        checked_at=checked_at,
        verification_mode=verification_mode,
        latency=latency,
        probes=probes,
        transitions=transitions,
        backoff_schedule_ms=backoff_schedule,
    )
