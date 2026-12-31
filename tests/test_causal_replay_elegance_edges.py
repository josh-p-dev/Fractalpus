"""Behavioral edge-case tests for causal_replay and elegance_gate fail-closed hardening."""
from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.causal_replay import (
    CausalNode,
    CausalSCM,
    DoublyRobustOPE,
    ExecutionDAG,
    LoggedTrace,
    VouchContract,
    evaluate_routing_policy_dr_ope,
)
from fractalpus.elegance_gate import (
    _compute_score,
    analyze_file_elegance,
    analyze_source_elegance,
    audit_changed_elegance,
    check_elegance_regression,
)


def _simple_dag() -> ExecutionDAG:
    return ExecutionDAG(
        trace_id="t1",
        nodes={
            "x": CausalNode(node_id="x", parents=(), value=1.0),
            "y": CausalNode(
                node_id="y",
                parents=("x",),
                mechanism=lambda p, _n: float(p["x"]) * 2.0,
                value=2.0,
            ),
        },
    )


def _valid_traces(n: int = 10) -> list[LoggedTrace]:
    return [
        LoggedTrace(
            trace_id=f"tr-{i}",
            context={"state": "s"},
            action="a",
            propensity=0.5,
            reward=1.0,
            outcome_pred=0.5,
        )
        for i in range(n)
    ]


class TestCausalReplayEdges:
    def test_execution_dag_from_dict_rejects_non_mapping(self) -> None:
        with pytest.raises(TypeError):
            ExecutionDAG.from_dict(["not", "a", "mapping"])  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            ExecutionDAG.from_dict({"nodes": ["bad"]})

    def test_counterfactual_replay_rejects_bad_baseline(self) -> None:
        dag = _simple_dag()
        with pytest.raises(ValueError):
            CausalSCM.counterfactual_replay(dag, {"x": 2.0}, "y", baseline_outcome=math.nan)
        with pytest.raises(ValueError):
            CausalSCM.counterfactual_replay(dag, {"x": 2.0}, "y", baseline_outcome=math.inf)
        with pytest.raises(TypeError):
            CausalSCM.counterfactual_replay(dag, {"x": 2.0}, "y", baseline_outcome=True)  # type: ignore[arg-type]

    def test_counterfactual_replay_rejects_non_finite_delta(self) -> None:
        dag = _simple_dag()
        with pytest.raises(ValueError):
            CausalSCM.counterfactual_replay(dag, {"x": math.inf}, "y")

    def test_logged_trace_from_any_rejects_invalid_values(self) -> None:
        with pytest.raises(TypeError):
            LoggedTrace.from_any("not-a-trace")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            LoggedTrace.from_any({"action": "a", "propensity": True, "reward": 1.0})
        with pytest.raises(ValueError):
            LoggedTrace.from_any({"action": "a", "propensity": math.nan, "reward": 1.0})
        with pytest.raises(ValueError):
            LoggedTrace.from_any({"action": "a", "propensity": 0.5, "reward": math.inf})
        with pytest.raises(ValueError):
            LoggedTrace.from_any(
                {"action": "a", "propensity": 0.5, "reward": 1.0, "outcome_pred": -math.inf}
            )

    def test_dr_ope_rejects_bad_hyperparameters(self) -> None:
        traces = _valid_traces()
        policy = {"s": "a"}
        with pytest.raises(ValueError):
            DoublyRobustOPE.evaluate_counterfactual_policy(traces, policy, clip_min=0.0)
        with pytest.raises(ValueError):
            DoublyRobustOPE.evaluate_counterfactual_policy(traces, policy, clip_min=5.0, clip_max=2.0)
        with pytest.raises(ValueError):
            DoublyRobustOPE.evaluate_counterfactual_policy(traces, policy, alpha=0.0)
        with pytest.raises(ValueError):
            DoublyRobustOPE.evaluate_counterfactual_policy(traces, policy, alpha=1.0)
        with pytest.raises(ValueError):
            DoublyRobustOPE.evaluate_counterfactual_policy(traces, policy, min_ess=-1.0)
        with pytest.raises(ValueError):
            DoublyRobustOPE.evaluate_counterfactual_policy(traces, policy, n_bootstrap=0)
        with pytest.raises(ValueError):
            DoublyRobustOPE.evaluate_counterfactual_policy(traces, policy, n_bootstrap=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            DoublyRobustOPE.evaluate_counterfactual_policy(traces, policy, baseline_value=math.nan)

    def test_dr_ope_rejects_non_finite_model_outputs(self) -> None:
        traces = _valid_traces(4)
        policy = {"s": "a"}
        with pytest.raises(ValueError):
            DoublyRobustOPE.compute_dr_terms(traces, policy, propensity_fn=lambda _c, _a: math.nan)
        with pytest.raises(ValueError):
            DoublyRobustOPE.compute_dr_terms(traces, policy, outcome_model=lambda _c, _a: math.inf)

    def test_routing_policy_dr_ope_rejects_bad_switch_tau_and_alpha(self) -> None:
        traces = _valid_traces(4)
        policy = {"s": "a"}
        with pytest.raises(ValueError):
            evaluate_routing_policy_dr_ope(traces, policy, switch_tau=-0.1)
        with pytest.raises(ValueError):
            evaluate_routing_policy_dr_ope(traces, policy, switch_tau=math.nan)
        with pytest.raises(ValueError):
            evaluate_routing_policy_dr_ope(traces, policy, alpha=1.5)

    def test_vouch_contract_rejects_tampered_and_non_finite(self) -> None:
        with pytest.raises(ValueError):
            VouchContract.commit_prediction("", {"k": 1}, 0.0, 0.0, 0.0)
        with pytest.raises(TypeError):
            VouchContract.commit_prediction("p", ["not-mapping"], 0.0, 0.0, 0.0)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            VouchContract.commit_prediction("p", {"k": 1}, math.nan, 0.0, 0.0)
        with pytest.raises(TypeError):
            VouchContract.commit_prediction("p", {"k": 1}, 0.0, True, 0.0)  # type: ignore[arg-type]

        contract = VouchContract.commit_prediction("p", {"k": 1}, 10.0, -0.5, 0.1)
        with pytest.raises(TypeError):
            VouchContract.audit_contract(contract, ["bad"])  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            VouchContract.audit_contract(contract, {"delta_pass_rate": math.inf})
        receipt = VouchContract.audit_contract(
            contract, {"delta_tokens": 10.0, "delta_latency_s": -0.5, "delta_pass_rate": 0.1}
        )
        assert receipt.hash_verified is True
        assert receipt.status == "VERIFIED"

        tampered = VouchContract(
            contract_id=contract.contract_id,
            policy_name=contract.policy_name,
            intervention=contract.intervention,
            predicted_delta_tokens=999.0,
            predicted_delta_latency_s=contract.predicted_delta_latency_s,
            predicted_delta_pass_rate=contract.predicted_delta_pass_rate,
            payload_hash=contract.payload_hash,
            created_at=contract.created_at,
        )
        tampered_receipt = VouchContract.audit_contract(tampered, {"delta_pass_rate": 0.1})
        assert tampered_receipt.hash_verified is False
        assert tampered_receipt.status == "TAMPERED"


class TestEleganceGateEdges:
    def test_compute_score_rejects_bool_and_negative(self) -> None:
        with pytest.raises(ValueError):
            _compute_score(True, 0)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            _compute_score(0, -1)
        assert _compute_score(0, 0) == 100

    def test_analyze_source_elegance_rejects_bad_types_and_thresholds(self) -> None:
        with pytest.raises(TypeError):
            analyze_source_elegance(123)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            analyze_source_elegance("x = 1\n", max_func_lines=0)
        with pytest.raises(ValueError):
            analyze_source_elegance("x = 1\n", max_nesting=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            analyze_source_elegance("x = 1\n", min_dup_lines=-1)

    def test_check_elegance_regression_rejects_bad_types_and_thresholds(self) -> None:
        with pytest.raises(TypeError):
            check_elegance_regression(123, "x = 1\n")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            check_elegance_regression(None, 456)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            check_elegance_regression("x = 1\n", "x = 2\n", max_nesting=0)

    def test_analyze_file_elegance_rejects_bad_thresholds(self, tmp_path: Path) -> None:
        target = tmp_path / "sample.py"
        target.write_text('"""Sample module."""\n\nx = 1\n', encoding="utf-8")
        with pytest.raises(ValueError):
            analyze_file_elegance(target, max_func_lines=-5)
        report = analyze_file_elegance(target)
        assert report["elegance_score"] == 100

    def test_audit_changed_elegance_rejects_non_bool_strict(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError):
            audit_changed_elegance(tmp_path, files=[], strict=1)  # type: ignore[arg-type]
        res = audit_changed_elegance(tmp_path, files=[], strict=True)
        assert res["ok"] is True
        assert res["elegance_score"] == 100
