"""Fail-closed edge tests for fractalpus.smartscripts.breakers and canary."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.smartscripts.breakers import (
    CircuitBreakerPolicy,
    SmartScriptCircuitBreaker,
    check_g1_preflight,
    check_g2_retry_cause,
    check_g3_freshness_contract,
    check_g4_author_loop,
    check_g6_payload_merge_gate,
)
from fractalpus.smartscripts.canary import (
    compare_shadow_vs_baseline,
    probe_runtime_drift,
    quarantine_on_repeated_divergence,
    validate_canary_pass_gate,
)


def test_g1_preflight_rejects_bool_and_negative_min_free_bytes(tmp_path: Path) -> None:
    res_bool = check_g1_preflight(worktree_path=tmp_path, min_free_bytes=True)
    assert res_bool.status == "TRIP"
    assert res_bool.code == "G1_INVALID_CONFIG"
    assert res_bool.exit_code != 0

    res_neg = check_g1_preflight(worktree_path=tmp_path, min_free_bytes=-1)
    assert res_neg.status == "TRIP"
    assert res_neg.code == "G1_INVALID_CONFIG"
    assert res_neg.exit_code != 0


def test_g2_retry_cause_rejects_bool_and_non_positive_threshold() -> None:
    for bad in (True, False, 0, -2):
        res = check_g2_retry_cause(max_same_cause=bad)  # type: ignore[arg-type]
        assert res.status == "TRIP"
        assert res.code == "G2_INVALID_CONFIG"
        assert res.exit_code != 0


def test_g3_freshness_contract_rejects_non_finite_and_negative_max_age() -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), -1.0):
        res = check_g3_freshness_contract(
            timestamp_iso="2026-01-01T00:00:00Z",
            max_age_s=bad,
            now_s=1_767_225_600.0,
        )
        assert res.status == "TRIP"
        assert res.code == "G3_CONTRACT_STALE"
        assert res.exit_code != 0


def test_g4_author_loop_rejects_bool_and_non_positive_max_repeats() -> None:
    for bad in (True, False, 0, -3):
        res = check_g4_author_loop(max_repeats=bad)  # type: ignore[arg-type]
        assert res.status == "TRIP"
        assert res.code == "G4_INVALID_CONFIG"
        assert res.exit_code != 0


def test_g6_merge_gate_rejects_bool_exit_code_as_pass() -> None:
    res_false = check_g6_payload_merge_gate(gate_exit_codes={"lint": False})  # type: ignore[dict-item]
    assert res_false.status == "TRIP"
    assert res_false.code == "G6_MERGE_GATE_BLOCKED"

    res_str = check_g6_payload_merge_gate(gate_exit_codes={"lint": "0"})  # type: ignore[dict-item]
    assert res_str.status == "TRIP"
    assert res_str.code == "G6_MERGE_GATE_BLOCKED"


def test_circuit_breaker_invalid_state_fails_closed() -> None:
    cb = SmartScriptCircuitBreaker("demo", CircuitBreakerPolicy(failure_threshold=1, cooldown_s=10.0))
    cb.state = "corrupt_state"
    allowed, reason = cb.allow_execution(now_s=100.0)
    assert allowed is False
    assert reason == "invalid_state"


def test_circuit_breaker_record_failure_handles_non_finite_now_s() -> None:
    cb = SmartScriptCircuitBreaker("demo", CircuitBreakerPolicy(failure_threshold=1, cooldown_s=30.0))
    transition = cb.record_failure("boom", now_s=float("nan"))
    assert transition is not None
    assert transition.to_state == "open"
    assert cb.opened_at_s is not None
    assert math.isfinite(cb.opened_at_s)


def test_circuit_breaker_nan_cooldown_stays_closed_to_execution() -> None:
    cb = SmartScriptCircuitBreaker("demo", CircuitBreakerPolicy(failure_threshold=1, cooldown_s=float("nan")))
    cb.record_failure("boom", now_s=100.0)
    allowed, reason = cb.allow_execution(now_s=9999.0)
    assert allowed is False
    assert reason == "open_cooldown"


def test_validate_canary_pass_gate_fail_closed_edges() -> None:
    assert validate_canary_pass_gate(None)[0] is False
    assert validate_canary_pass_gate({})[0] is False
    assert validate_canary_pass_gate({"samples": True, "pass_rate": 1.0})[0] is False
    assert validate_canary_pass_gate({"samples": 5, "pass_rate": float("nan")})[0] is False
    assert validate_canary_pass_gate({"samples": 5, "pass_rate": 1.5})[0] is False
    assert validate_canary_pass_gate({"samples": 5, "error_rate": -0.1})[0] is False
    assert validate_canary_pass_gate({"samples": 5, "error_rate": False})[0] is False
    assert validate_canary_pass_gate({"samples": 5, "pass_rate": 1.0, "error_rate": 0.0}) == (True, "ok")


def test_probe_runtime_drift_fails_closed_on_unknown_breaker_state() -> None:
    receipt = probe_runtime_drift("demo-skill", breaker_state="corrupt_unknown")
    assert receipt.drifted is True
    assert receipt.drift_kind == "invalid_breaker_state"
    assert receipt.severity == "critical"
    assert receipt.recommended_action == "recompile"


def test_compare_shadow_vs_baseline_detects_non_finite_and_bool_int() -> None:
    r_bool = compare_shadow_vs_baseline("demo", {"ok": 1}, {"ok": True})
    assert r_bool.matched is False
    assert r_bool.divergence_kind == "type_mismatch"

    r_nan = compare_shadow_vs_baseline("demo", {"score": float("nan")}, {"score": float("nan")})
    assert r_nan.matched is False
    assert any(d["kind"] == "non_finite_value" for d in r_nan.diffs)


def test_quarantine_on_repeated_divergence_rejects_bad_threshold(tmp_path: Path) -> None:
    receipt = compare_shadow_vs_baseline("demo", {"a": 1}, {"a": 2})
    for bad in (True, False, 0, -1):
        with pytest.raises(ValueError, match="divergence_threshold"):
            quarantine_on_repeated_divergence("demo", receipt, store_dir=tmp_path, divergence_threshold=bad)  # type: ignore[arg-type]
