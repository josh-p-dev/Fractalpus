"""Behavioral tests for yield_bridge_failover_verifier (HC-2 #9239)."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from typing import Any

import pytest

from fractalpus.ghost_hands.native_yield_gate_bridge import (
    DEFAULT_YIELD_THRESHOLD_MS,
    evaluate_yield_gate,
    evaluate_yield_gate_stdlib,
)
from fractalpus.ghost_hands.yield_bridge_failover_verifier import (
    compute_backoff_delay_ms,
    evaluate_with_failover,
    summarize_latencies,
    verify_yield_gate_failover,
)


def _clear_payload() -> dict[str, Any]:
    return {
        "human_input_age_ms": DEFAULT_YIELD_THRESHOLD_MS + 500,
        "yield_threshold_ms": DEFAULT_YIELD_THRESHOLD_MS,
        "lease_active": True,
        "action_class": "hardware",
    }


def _interrupt_payload() -> dict[str, Any]:
    return {
        "human_input_age_ms": 150,
        "yield_threshold_ms": DEFAULT_YIELD_THRESHOLD_MS,
        "lease_active": True,
        "action_class": "hardware",
    }


def test_healthy_native_runner_and_parity() -> None:
    def healthy_runner(raw: Any, *, timeout_s: float = 2.0) -> dict[str, Any]:
        del timeout_s
        return evaluate_yield_gate_stdlib(raw) | {"backend": "native_blood_s0"}

    report = verify_yield_gate_failover(
        native_runner=healthy_runner,
        interrupt_samples=4,
        latency_budget_ms=500.0,
    )
    assert report.status == "pass"
    assert report.failover_mode == "native_primary"
    assert report.verification_mode == "live_verified"
    assert report.latency.sample_count == 4
    assert report.latency.within_budget is True
    assert report.latency.min_ms >= 0.0
    assert report.latency.max_ms >= report.latency.min_ms


def test_timeout_failover_preserves_fail_safe_semantics() -> None:
    def timeout_runner(raw: Any, *, timeout_s: float = 2.0) -> dict[str, Any]:
        del raw
        raise subprocess.TimeoutExpired(cmd="yield_gate_s0", timeout=timeout_s)

    result, state, error = evaluate_with_failover(
        _interrupt_payload(),
        timeout_s=0.05,
        native_runner=timeout_runner,
    )
    assert state == "fallback_timeout"
    assert "TimeoutExpired" in error
    assert result["allow"] is False
    assert result["verdict"] == "yield"
    assert "RECENT_HUMAN_INPUT" in result["reason_codes"]


def test_error_and_malformed_native_failover() -> None:
    def error_runner(raw: Any, *, timeout_s: float = 2.0) -> dict[str, Any]:
        del raw, timeout_s
        raise RuntimeError("bridge crashed")

    err_res, err_state, err_msg = evaluate_with_failover(
        _interrupt_payload(),
        native_runner=error_runner,
    )
    assert err_state == "fallback_error"
    assert "RuntimeError" in err_msg
    assert err_res["allow"] is False
    assert err_res["verdict"] == "yield"

    def malformed_runner(raw: Any, *, timeout_s: float = 2.0) -> dict[str, Any]:
        del raw, timeout_s
        return {"unexpected": True}

    mal_res, mal_state, mal_msg = evaluate_with_failover(
        _interrupt_payload(),
        native_runner=malformed_runner,
    )
    assert mal_state == "fallback_malformed"
    assert "malformed" in mal_msg
    assert mal_res["allow"] is False
    assert mal_res["verdict"] == "yield"


def test_missing_binary_failover_and_backoff_schedule() -> None:
    report = verify_yield_gate_failover(
        binary_path="missing_yield_gate_s0_binary",
        backoff_attempts=4,
        base_delay_ms=10.0,
        backoff_factor=2.0,
        backoff_ceiling_ms=50.0,
        latency_budget_ms=500.0,
    )
    assert report.status == "degraded"
    assert report.failover_mode == "stdlib_failover"
    assert report.verification_mode == "unit_verified"
    assert report.backoff_schedule_ms == [10.0, 20.0, 40.0, 50.0]
    assert any(t["to"] == "fallback_unavailable" for t in report.transitions)


def test_backoff_and_latency_summary_validation() -> None:
    assert compute_backoff_delay_ms(0, base_delay_ms=20.0, factor=2.0, ceiling_ms=100.0) == 20.0
    assert compute_backoff_delay_ms(3, base_delay_ms=20.0, factor=2.0, ceiling_ms=100.0) == 100.0
    with pytest.raises(ValueError, match="attempt"):
        compute_backoff_delay_ms(-1)

    summary = summarize_latencies([1.0, 2.0, 3.0, 4.0, 5.0], budget_ms=10.0)
    assert summary.sample_count == 5
    assert summary.min_ms == 1.0
    assert summary.max_ms == 5.0
    assert summary.mean_ms == 3.0
    assert summary.within_budget is True

    empty = summarize_latencies([], budget_ms=10.0)
    assert empty.sample_count == 0
    assert empty.within_budget is False


def test_report_json_roundtrip_and_utc_timestamp() -> None:
    report = verify_yield_gate_failover(
        binary_path="missing_yield_gate_s0_binary",
        interrupt_samples=2,
        latency_budget_ms=500.0,
    )
    raw = json.dumps(report.to_dict())
    decoded = json.loads(raw)
    for key in ("status", "reasons", "failover_mode", "checked_at", "latency", "probes"):
        assert key in decoded
    parsed_ts = datetime.fromisoformat(decoded["checked_at"])
    assert parsed_ts.tzinfo is not None
    assert parsed_ts.utcoffset().total_seconds() == 0


def test_backward_compat_bridge_entrypoints() -> None:
    clear = evaluate_yield_gate(_clear_payload(), binary_path="missing_yield_gate_s0_binary")
    assert clear["allow"] is True
    assert clear["verdict"] == "allow"

    recent = evaluate_yield_gate_stdlib(_interrupt_payload())
    assert recent["allow"] is False
    assert recent["verdict"] == "yield"
    assert "RECENT_HUMAN_INPUT" in recent["reason_codes"]
