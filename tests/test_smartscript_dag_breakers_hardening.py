"""Hardening tests for SmartScript v2 DAG executor and G1-G6 circuit breakers."""

from __future__ import annotations

import math
import types

import pytest

from fractalpus.smartscripts.breakers import (
    CircuitBreakerPolicy,
    SmartScriptCircuitBreaker,
    _trip,
    _utc_iso,
    check_g2_retry_cause,
    check_g3_freshness_contract,
    fingerprint_cause,
)
from fractalpus.smartscripts.dag import DagNode, DagPlan, DagValidationError
from fractalpus.smartscripts.dag_executor import (
    compute_execution_waves,
    execute_step,
)


def _make_node(node_id: str, depends_on: tuple[str, ...] = ()) -> DagNode:
    return DagNode(id=node_id, kind="det", depends_on=depends_on, spec={"ref": node_id})


def _make_plan(plan_id: str, nodes: list[DagNode]) -> DagPlan:
    return DagPlan(
        plan_id=plan_id,
        nodes=tuple(nodes),
        topo_order=tuple(n.id for n in nodes),
    )


def test_compute_execution_waves_rejects_cycle() -> None:
    plan = _make_plan("cycle-plan", [_make_node("a", ("b",)), _make_node("b", ("a",))])
    with pytest.raises(DagValidationError, match="cycle"):
        compute_execution_waves(plan)


def test_compute_execution_waves_rejects_self_loop() -> None:
    plan = _make_plan("self-loop-plan", [_make_node("a", ("a",))])
    with pytest.raises(DagValidationError):
        compute_execution_waves(plan)


def test_compute_execution_waves_rejects_missing_dependency() -> None:
    plan = _make_plan("missing-dep-plan", [_make_node("a", ("ghost_node",))])
    with pytest.raises(DagValidationError, match="missing"):
        compute_execution_waves(plan)


def test_compute_execution_waves_rejects_duplicate_node_id() -> None:
    plan = _make_plan("dup-plan", [_make_node("a"), _make_node("a")])
    with pytest.raises(DagValidationError, match="Duplicate"):
        compute_execution_waves(plan)


def test_compute_execution_waves_orders_parallel_waves() -> None:
    plan = _make_plan(
        "ok-plan",
        [_make_node("a"), _make_node("b"), _make_node("c", ("a", "b"))],
    )
    waves = compute_execution_waves(plan)
    assert len(waves) == 2
    assert [n.id for n in waves[0]] == ["a", "b"]
    assert [n.id for n in waves[1]] == ["c"]


def test_execute_step_retry_exhaustion_and_nonfinite_backoff() -> None:
    calls = 0

    class _FakeRuntime:
        def _execute_step_once(self, step, resolved_params, context):
            nonlocal calls
            calls += 1
            return {
                "step_index": step.step_index,
                "succeeded": False,
                "exit_code": 1,
                "stdout": "",
                "stderr": "boom",
                "outputs": {},
                "error_message": "boom",
            }

    step = types.SimpleNamespace(
        step_index=0,
        step_kind="python_callable",
        action="noop_fail",
        params={},
        retry_max=2,
        retry_backoff_s=math.inf,
        avg_tokens_used=0,
        timeout_s=5.0,
        expected_exit_code=0,
    )
    res = execute_step(_FakeRuntime(), step, {}, {})
    assert res["succeeded"] is False
    assert res["attempts"] == 3
    assert calls == 3


def test_execute_step_retry_succeeds_before_exhaustion_with_nan_backoff() -> None:
    calls = 0

    class _FakeRuntime:
        def _execute_step_once(self, step, resolved_params, context):
            nonlocal calls
            calls += 1
            ok = calls == 2
            return {
                "step_index": step.step_index,
                "succeeded": ok,
                "exit_code": 0 if ok else 1,
                "stdout": "",
                "stderr": "" if ok else "transient",
                "outputs": {"ok": ok},
                "error_message": "" if ok else "transient",
            }

    step = types.SimpleNamespace(
        step_index=0,
        step_kind="python_callable",
        action="flaky_ok",
        params={},
        retry_max=3,
        retry_backoff_s=math.nan,
        avg_tokens_used=0,
        timeout_s=5.0,
        expected_exit_code=0,
    )
    res = execute_step(_FakeRuntime(), step, {}, {})
    assert res["succeeded"] is True
    assert res["attempts"] == 2


def test_circuit_breaker_closed_open_half_open_closed() -> None:
    cb = SmartScriptCircuitBreaker(
        "skill-a",
        policy=CircuitBreakerPolicy(
            failure_threshold=2,
            cooldown_s=10.0,
            half_open_success_threshold=1,
            demotion_open_cycles=3,
        ),
    )
    assert cb.allow_execution(now_s=100.0) == (True, "closed")
    assert cb.record_failure("err1", now_s=101.0) is None
    assert cb.state == "closed"

    tr = cb.record_failure("err2", now_s=102.0)
    assert tr is not None and tr.to_state == "open"
    assert cb.allow_execution(now_s=105.0) == (False, "open_cooldown")

    assert cb.allow_execution(now_s=112.0) == (True, "half_open_probe")
    assert cb.state == "half_open"

    tr_close = cb.record_success(now_s=113.0)
    assert tr_close is not None and tr_close.to_state == "closed"
    assert cb.state == "closed"
    assert cb.consecutive_failures == 0
    assert cb.open_cycles == 0


def test_circuit_breaker_half_open_reopens_then_demotes() -> None:
    cb = SmartScriptCircuitBreaker(
        "skill-b",
        policy=CircuitBreakerPolicy(
            failure_threshold=1,
            cooldown_s=5.0,
            demotion_open_cycles=3,
        ),
    )
    tr1 = cb.record_failure("f1", now_s=10.0)
    assert tr1 is not None and tr1.to_state == "open"

    assert cb.allow_execution(now_s=15.0) == (True, "half_open_probe")
    tr2 = cb.record_failure("f2", now_s=16.0)
    assert tr2 is not None and tr2.to_state == "open"

    assert cb.allow_execution(now_s=21.0) == (True, "half_open_probe")
    tr3 = cb.record_failure("f3", now_s=22.0)
    assert tr3 is not None and tr3.to_state == "demoted"
    assert cb.allow_execution(now_s=1000.0) == (False, "demoted")


def test_circuit_breaker_nan_cooldown_fails_closed() -> None:
    cb = SmartScriptCircuitBreaker(
        "skill-nan",
        policy=CircuitBreakerPolicy(failure_threshold=1, cooldown_s=math.nan),
    )
    cb.record_failure("f1", now_s=10.0)
    assert cb.state == "open"
    assert cb.allow_execution(now_s=999999.0) == (False, "open_cooldown")


def test_g3_freshness_contract_fails_closed_on_nan_or_negative_max_age() -> None:
    ts = _utc_iso(1000.0)
    res_nan = check_g3_freshness_contract(timestamp_iso=ts, max_age_s=math.nan, now_s=1001.0)
    assert res_nan.status == "TRIP"
    assert res_nan.code == "G3_CONTRACT_STALE"

    res_neg = check_g3_freshness_contract(timestamp_iso=ts, max_age_s=-1.0, now_s=1001.0)
    assert res_neg.status == "TRIP"
    assert res_neg.code == "G3_CONTRACT_STALE"


def test_trip_sanitizes_nonfinite_expiry() -> None:
    res_inf = _trip("G1", "G1_TEST", "test inf", expiry_s=math.inf, now_s=1000.0)
    assert res_inf.status == "TRIP"
    assert res_inf.expiry is not None

    res_nan = _trip("G1", "G1_TEST", "test nan", expiry_s=math.nan, now_s=1000.0)
    assert res_nan.status == "TRIP"
    assert res_nan.expiry is not None


def test_g2_retry_cause_trips_on_repeated_signature() -> None:
    fp = fingerprint_cause("Timeout on step A")
    res = check_g2_retry_cause(
        cause_signature="Timeout on step A",
        cause_counts={fp: 3},
        max_same_cause=3,
        now_s=1000.0,
    )
    assert res.status == "TRIP"
    assert res.code == "G2_CAUSE_LOOP_TRIP"
