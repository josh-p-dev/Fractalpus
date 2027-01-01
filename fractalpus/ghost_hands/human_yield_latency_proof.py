"""Pure-stdlib human-input-yield latency verification harness.

Measures actual decision latency via ``time.perf_counter_ns()`` across critical
mid-automation yield, pause, and fail-safe triggers without faking or clamping
observed timings.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

NATIVE_TARGET_US = 14.2
SUB_MS_THRESHOLD_US = 1000.0

EvaluatorFn = Callable[[dict[str, Any] | str | bytes], dict[str, Any]]


@dataclass(frozen=True)
class YieldProbeCase:
    """Single probe scenario exercised against a yield-gate evaluator."""

    name: str
    payload: dict[str, Any] | str | bytes
    expected_allow: bool
    expected_verdict: str | None = None
    required_reason: str | None = None


@dataclass(frozen=True)
class YieldProbeSample:
    """Measured outcome of a single yield-gate probe invocation."""

    case_name: str
    expected_allow: bool
    expected_verdict: str | None
    required_reason: str | None
    actual_allow: bool
    actual_verdict: str
    reason_codes: tuple[str, ...]
    latency_us: float
    correct: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_name": self.case_name,
            "expected_allow": self.expected_allow,
            "expected_verdict": self.expected_verdict,
            "required_reason": self.required_reason,
            "actual_allow": self.actual_allow,
            "actual_verdict": self.actual_verdict,
            "reason_codes": list(self.reason_codes),
            "latency_us": self.latency_us,
            "correct": self.correct,
        }


@dataclass(frozen=True)
class YieldLatencyStats:
    """Summary latency distribution in microseconds."""

    sample_count: int
    min_us: float
    p50_us: float
    p95_us: float
    p99_us: float
    max_us: float
    mean_us: float
    meets_sub_ms: bool
    meets_native_target: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "min_us": self.min_us,
            "p50_us": self.p50_us,
            "p95_us": self.p95_us,
            "p99_us": self.p99_us,
            "max_us": self.max_us,
            "mean_us": self.mean_us,
            "meets_sub_ms": self.meets_sub_ms,
            "meets_native_target": self.meets_native_target,
        }


@dataclass(frozen=True)
class HumanYieldLatencyReport:
    """Full verification report for a human-input-yield latency run."""

    backend: str
    verification_mode: str
    iterations: int
    all_verdicts_correct: bool
    failed_cases: tuple[str, ...]
    stats: YieldLatencyStats
    samples: tuple[YieldProbeSample, ...]
    native_target_us: float = NATIVE_TARGET_US
    sub_ms_threshold_us: float = SUB_MS_THRESHOLD_US

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "verification_mode": self.verification_mode,
            "iterations": self.iterations,
            "all_verdicts_correct": self.all_verdicts_correct,
            "failed_cases": list(self.failed_cases),
            "stats": self.stats.to_dict(),
            "samples": [sample.to_dict() for sample in self.samples],
            "native_target_us": self.native_target_us,
            "sub_ms_threshold_us": self.sub_ms_threshold_us,
        }


def default_yield_probe_cases() -> tuple[YieldProbeCase, ...]:
    """Canonical mid-automation yield, pause, fail-safe, and clear probe suite."""
    return (
        YieldProbeCase(
            name="recent_human_input",
            payload={
                "human_input_age_ms": 120,
                "yield_threshold_ms": 2000,
                "lease_active": True,
                "action_class": "input",
            },
            expected_allow=False,
            expected_verdict="yield",
            required_reason="RECENT_HUMAN_INPUT",
        ),
        YieldProbeCase(
            name="emergency_stop",
            payload={
                "human_input_age_ms": 5000,
                "emergency_stop": True,
                "lease_active": True,
                "action_class": "input",
            },
            expected_allow=False,
            expected_verdict="pause",
            required_reason="EMERGENCY_STOP",
        ),
        YieldProbeCase(
            name="payment_wall",
            payload={
                "human_input_age_ms": 5000,
                "payment_wall": True,
                "lease_active": True,
                "action_class": "input",
            },
            expected_allow=False,
            expected_verdict="pause",
            required_reason="PAYMENT_WALL",
        ),
        YieldProbeCase(
            name="mfa_wall",
            payload={
                "human_input_age_ms": 5000,
                "mfa_wall": True,
                "lease_active": True,
                "action_class": "input",
            },
            expected_allow=False,
            expected_verdict="pause",
            required_reason="MFA_WALL",
        ),
        YieldProbeCase(
            name="auth_wall",
            payload={
                "human_input_age_ms": 5000,
                "auth_wall": True,
                "lease_active": True,
                "action_class": "input",
            },
            expected_allow=False,
            expected_verdict="pause",
            required_reason="AUTH_WALL",
        ),
        YieldProbeCase(
            name="tier_b_wall",
            payload={
                "human_input_age_ms": 5000,
                "tier_b_wall": True,
                "lease_active": True,
                "action_class": "tier_b",
            },
            expected_allow=False,
            expected_verdict="pause",
            required_reason="TIER_B_WALL",
        ),
        YieldProbeCase(
            name="lease_inactive_hardware",
            payload={
                "human_input_age_ms": 5000,
                "lease_active": False,
                "action_class": "hardware",
            },
            expected_allow=False,
            expected_verdict="yield",
            required_reason="LEASE_INACTIVE",
        ),
        YieldProbeCase(
            name="malformed_empty_input",
            payload="   ",
            expected_allow=False,
            expected_verdict=None,
            required_reason=None,
        ),
        YieldProbeCase(
            name="clear_automation_state",
            payload={
                "human_input_age_ms": 5000,
                "yield_threshold_ms": 2000,
                "lease_active": True,
                "action_class": "input",
            },
            expected_allow=True,
            expected_verdict="allow",
            required_reason="CLEAR",
        ),
    )


def _nearest_rank_percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        raise ValueError("Cannot compute percentile of empty sequence")
    rank = max(1, math.ceil((pct / 100.0) * len(sorted_values)))
    return float(sorted_values[min(rank - 1, len(sorted_values) - 1)])


def compute_latency_stats(
    latencies_us: Sequence[float],
    *,
    native_target_us: float = NATIVE_TARGET_US,
    sub_ms_threshold_us: float = SUB_MS_THRESHOLD_US,
) -> YieldLatencyStats:
    """Compute honest min/p50/p95/p99/max/mean statistics in microseconds."""
    if not latencies_us:
        raise ValueError("latencies_us must contain at least one measurement")
    ordered = sorted(float(val) for val in latencies_us)
    p50 = _nearest_rank_percentile(ordered, 50.0)
    p95 = _nearest_rank_percentile(ordered, 95.0)
    p99 = _nearest_rank_percentile(ordered, 99.0)
    mean_us = sum(ordered) / len(ordered)
    return YieldLatencyStats(
        sample_count=len(ordered),
        min_us=ordered[0],
        p50_us=p50,
        p95_us=p95,
        p99_us=p99,
        max_us=ordered[-1],
        mean_us=mean_us,
        meets_sub_ms=p99 < sub_ms_threshold_us,
        meets_native_target=p95 <= native_target_us,
    )


def _check_sample_correct(case: YieldProbeCase, result: dict[str, Any]) -> bool:
    actual_allow = bool(result.get("allow", True))
    actual_verdict = str(result.get("verdict", ""))
    reasons = tuple(str(code) for code in result.get("reason_codes", ()))
    if actual_allow != case.expected_allow:
        return False
    if case.expected_verdict is not None and actual_verdict != case.expected_verdict:
        return False
    return case.required_reason is None or case.required_reason in reasons


def measure_human_yield_latency(
    evaluator: EvaluatorFn,
    *,
    cases: Sequence[YieldProbeCase] | None = None,
    iterations: int = 20,
    backend: str | None = None,
    verification_mode: str | None = None,
    native_target_us: float = NATIVE_TARGET_US,
    sub_ms_threshold_us: float = SUB_MS_THRESHOLD_US,
) -> HumanYieldLatencyReport:
    """Measure real human-input-yield decision latency across the probe suite."""
    if iterations < 1:
        raise ValueError("iterations must be >= 1")
    probe_cases = tuple(default_yield_probe_cases() if cases is None else cases)
    if not probe_cases:
        raise ValueError("cases must contain at least one YieldProbeCase")

    samples: list[YieldProbeSample] = []
    failed_cases: list[str] = []
    seen_backends: set[str] = set()

    for _ in range(iterations):
        for case in probe_cases:
            t0 = time.perf_counter_ns()
            result = evaluator(case.payload)
            t1 = time.perf_counter_ns()
            latency_us = (t1 - t0) / 1000.0
            if isinstance(result, dict):
                seen_backends.add(str(result.get("backend", "")))
                actual_allow = bool(result.get("allow", True))
                actual_verdict = str(result.get("verdict", ""))
                reason_codes = tuple(str(code) for code in result.get("reason_codes", ()))
                correct = _check_sample_correct(case, result)
            else:
                actual_allow = True
                actual_verdict = ""
                reason_codes = ()
                correct = False

            if not correct and case.name not in failed_cases:
                failed_cases.append(case.name)

            samples.append(
                YieldProbeSample(
                    case_name=case.name,
                    expected_allow=case.expected_allow,
                    expected_verdict=case.expected_verdict,
                    required_reason=case.required_reason,
                    actual_allow=actual_allow,
                    actual_verdict=actual_verdict,
                    reason_codes=reason_codes,
                    latency_us=latency_us,
                    correct=correct,
                )
            )

    if backend is not None:
        resolved_backend = backend
    elif "native_blood_s0" in seen_backends:
        resolved_backend = "native_blood_s0"
    else:
        resolved_backend = "stdlib_fallback"

    if verification_mode is not None:
        resolved_mode = verification_mode
    elif resolved_backend == "native_blood_s0":
        resolved_mode = "live_verified"
    else:
        resolved_mode = "unit_verified"

    stats = compute_latency_stats(
        [sample.latency_us for sample in samples],
        native_target_us=native_target_us,
        sub_ms_threshold_us=sub_ms_threshold_us,
    )
    return HumanYieldLatencyReport(
        backend=resolved_backend,
        verification_mode=resolved_mode,
        iterations=iterations,
        all_verdicts_correct=not failed_cases,
        failed_cases=tuple(failed_cases),
        stats=stats,
        samples=tuple(samples),
        native_target_us=native_target_us,
        sub_ms_threshold_us=sub_ms_threshold_us,
    )
