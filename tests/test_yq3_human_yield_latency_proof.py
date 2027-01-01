"""Behavioral tests for YQ-3 (#7648) human-input-yield latency verification harness."""

from __future__ import annotations

from typing import Any

from fractalpus.ghost_hands.human_yield_latency_proof import (
    NATIVE_TARGET_US,
    SUB_MS_THRESHOLD_US,
    compute_latency_stats,
    default_yield_probe_cases,
    measure_human_yield_latency,
)
from fractalpus.ghost_hands.native_yield_gate_bridge import (
    evaluate_yield_gate_stdlib,
    run_human_yield_latency_proof,
)


def test_compute_latency_stats_deterministic_percentiles() -> None:
    samples = [float(i) for i in range(1, 101)]
    stats = compute_latency_stats(samples)
    assert stats.sample_count == 100
    assert stats.min_us == 1.0
    assert stats.p50_us == 50.0
    assert stats.p95_us == 95.0
    assert stats.p99_us == 99.0
    assert stats.max_us == 100.0
    assert stats.mean_us == 50.5
    assert stats.meets_sub_ms is True
    assert stats.meets_native_target is False
    assert NATIVE_TARGET_US == 14.2
    assert SUB_MS_THRESHOLD_US == 1000.0


def test_measure_human_yield_latency_against_stdlib_covers_all_triggers() -> None:
    report = measure_human_yield_latency(
        evaluate_yield_gate_stdlib,
        iterations=5,
    )
    cases = default_yield_probe_cases()
    assert report.all_verdicts_correct is True
    assert report.failed_cases == ()
    assert report.backend == "stdlib_fallback"
    assert report.verification_mode == "unit_verified"
    assert report.stats.sample_count == len(cases) * 5
    assert report.stats.min_us >= 0.0
    assert report.stats.max_us >= report.stats.p99_us >= report.stats.p95_us >= report.stats.p50_us

    payload = report.to_dict()
    assert payload["all_verdicts_correct"] is True
    assert payload["backend"] == "stdlib_fallback"
    assert payload["verification_mode"] == "unit_verified"
    assert len(payload["samples"]) == len(cases) * 5


def test_measure_human_yield_latency_detects_faulty_evaluator() -> None:
    def faulty_evaluator(_raw: dict[str, Any] | str | bytes) -> dict[str, Any]:
        return {
            "ok": True,
            "backend": "stdlib_fallback",
            "verdict": "allow",
            "reason_codes": ["CLEAR"],
            "allow": True,
        }

    report = measure_human_yield_latency(faulty_evaluator, iterations=2)
    assert report.all_verdicts_correct is False
    assert "recent_human_input" in report.failed_cases
    assert "emergency_stop" in report.failed_cases
    assert "payment_wall" in report.failed_cases
    assert "mfa_wall" in report.failed_cases
    assert "auth_wall" in report.failed_cases
    assert "tier_b_wall" in report.failed_cases
    assert "lease_inactive_hardware" in report.failed_cases
    assert "malformed_empty_input" in report.failed_cases


def test_run_human_yield_latency_proof_bridge_wiring() -> None:
    result = run_human_yield_latency_proof(iterations=3, force_stdlib=True)
    assert result["all_verdicts_correct"] is True
    assert result["backend"] == "stdlib_fallback"
    assert result["verification_mode"] == "unit_verified"
    assert result["stats"]["sample_count"] == len(default_yield_probe_cases()) * 3
    assert result["native_target_us"] == NATIVE_TARGET_US
    assert result["sub_ms_threshold_us"] == SUB_MS_THRESHOLD_US
