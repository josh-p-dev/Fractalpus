"""Edge-case hardening tests for SmartScript v2 circuit breakers and healer."""

from __future__ import annotations

import json
import math
from pathlib import Path

from fractalpus.smartscripts.breakers import (
    CircuitBreakerPolicy,
    SmartScriptCircuitBreaker,
    check_g2_retry_cause,
    check_g3_freshness_contract,
    file_lock,
)
from fractalpus.smartscripts.compiler import SmartScriptStep
from fractalpus.smartscripts.healer import (
    SelfHealingEngine,
    StepFailureContext,
    propose_deterministic_repair,
)


def _make_step(*, timeout_s: float = 10.0, retry_max: int = 0, retry_backoff_s: float = 0.0) -> SmartScriptStep:
    return SmartScriptStep(
        step_index=0,
        modality="cli",
        step_kind="shell",
        action="run_probe",
        params={"argv": ["python", "-c", "print('ok')"]},
        timeout_s=timeout_s,
        retry_max=retry_max,
        retry_backoff_s=retry_backoff_s,
    )


def _make_ctx(step: SmartScriptStep, *, exit_code: int = 124, error_message: str = "timed out") -> StepFailureContext:
    return StepFailureContext(
        skill_id="edge-test-skill",
        version=1,
        failed_step_index=0,
        failed_step=step,
        resolved_params=dict(step.params),
        inputs={},
        prior_step_outputs=[],
        exit_code=exit_code,
        error_message=error_message,
    )


def test_breaker_trip_survives_nonfinite_now_s() -> None:
    for bad_now in (math.nan, math.inf, -math.inf):
        res = check_g3_freshness_contract(
            timestamp_iso="2026-01-01T00:00:00Z",
            max_age_s=60.0,
            now_s=bad_now,
        )
        assert res.status == "TRIP"
        assert res.code == "G3_CONTRACT_STALE"
        assert res.expiry is not None and res.expiry.endswith("Z")


def test_g2_retry_cause_sanitizes_nonfinite_expiry() -> None:
    res = check_g2_retry_cause(
        cause_signature="boom",
        cause_counts={"boom": 5},
        max_same_cause=2,
        expiry_s=math.nan,
        now_s=math.inf,
    )
    assert res.status == "TRIP"
    assert res.code == "G2_CAUSE_LOOP_TRIP"
    assert res.expiry is not None and res.expiry.endswith("Z")


def test_file_lock_treats_nonfinite_timeout_as_immediate(tmp_path: Path) -> None:
    lock_path = tmp_path / "nonfinite.lock"
    with file_lock(lock_path, timeout_s=math.inf, write_pid=False):
        try:
            with file_lock(lock_path, timeout_s=math.inf, write_pid=False):
                raise AssertionError("Expected LockContentionError on contended lock")
        except TimeoutError:
            pass


def test_circuit_breaker_recovers_from_corrupt_opened_at_s() -> None:
    cb = SmartScriptCircuitBreaker(
        "skill-a",
        policy=CircuitBreakerPolicy(failure_threshold=1, cooldown_s=60.0, demotion_open_cycles=3),
    )
    cb.record_failure("first", now_s=1000.0)
    assert cb.state == "open"
    for bad_ts in (math.nan, math.inf, -math.inf):
        cb.state = "open"
        cb.opened_at_s = bad_ts
        allowed, reason = cb.allow_execution(now_s=1001.0)
        assert allowed is True
        assert reason == "half_open_probe"
        assert cb.state == "half_open"


def test_circuit_breaker_recovers_from_backward_clock_skew() -> None:
    cb = SmartScriptCircuitBreaker(
        "skill-b",
        policy=CircuitBreakerPolicy(failure_threshold=1, cooldown_s=30.0, demotion_open_cycles=3),
    )
    cb.record_failure("first", now_s=5000.0)
    assert cb.state == "open"
    allowed, reason = cb.allow_execution(now_s=1000.0)
    assert allowed is False
    assert reason == "open_cooldown"
    assert cb.opened_at_s == 1000.0
    allowed_after, reason_after = cb.allow_execution(now_s=1030.0)
    assert allowed_after is True
    assert reason_after == "half_open_probe"


def test_healer_propose_deterministic_repair_sanitizes_nonfinite_timeout_and_backoff() -> None:
    for bad_val in (math.nan, math.inf, -math.inf, -5.0):
        step = _make_step(timeout_s=bad_val, retry_max=0, retry_backoff_s=bad_val)
        proposal = propose_deterministic_repair(_make_ctx(step, exit_code=124, error_message="timed out"))
        assert proposal is not None
        assert math.isfinite(proposal.patched_step.timeout_s)
        assert proposal.patched_step.timeout_s > 0.0
        assert math.isfinite(proposal.patched_step.retry_backoff_s)
        assert proposal.patched_step.retry_backoff_s >= 0.25


def test_healer_engine_timeout_and_retry_bump_sanitize_nonfinite_values() -> None:
    engine = SelfHealingEngine()
    for bad_val in (math.nan, math.inf, -10.0):
        step = _make_step(timeout_s=bad_val, retry_max=0, retry_backoff_s=bad_val)
        ctx = _make_ctx(step, exit_code=124, error_message="timeout")
        t_prop = engine._propose_deterministic_timeout_bump(ctx)
        assert t_prop is not None
        assert math.isfinite(t_prop.patched_step.timeout_s)
        assert t_prop.patched_step.timeout_s > 0.0
        r_prop = engine._propose_deterministic_retry_bump(ctx)
        assert r_prop is not None
        assert math.isfinite(r_prop.patched_step.retry_backoff_s)
        assert r_prop.patched_step.retry_backoff_s >= 0.25


def test_healer_record_failure_handles_corrupt_consecutive_failures(tmp_path: Path) -> None:
    skill_dir = tmp_path / "skill-corrupt"
    skill_dir.mkdir(parents=True)
    for bad_count in ("oops", None, True, math.nan, math.inf):
        (skill_dir / "health.json").write_text(
            json.dumps(
                {
                    "skill_id": "skill-corrupt",
                    "versions": {"1": {"consecutive_failures": bad_count}},
                }
            ),
            encoding="utf-8",
        )
        engine = SelfHealingEngine(max_consecutive_failures=3)
        engine._record_failure(skill_dir, "skill-corrupt", 1, "boom")
        loaded = json.loads((skill_dir / "health.json").read_text(encoding="utf-8"))
        assert loaded["versions"]["1"]["consecutive_failures"] == 1
        assert loaded["versions"]["1"]["degraded"] is False
