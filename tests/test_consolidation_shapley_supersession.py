"""Behavioral tests for counterfactual Shapley credit and belief supersession DAG."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.consolidation.counterfactual_shapley_credit import (
    ExecutionStep,
    ShapleyCreditReceipt,
    ShapleyStepAttribution,
    WorkflowExecutionDAG,
    amortized_antithetic_shapley,
    audit_themis_consistency,
    build_canonical_skip_workflow,
    compute_interventional_shapley,
    exact_interventional_shapley,
    recommend_skip_candidates,
    value_oracle_from_table,
)
from fractalpus.consolidation.supersession_graph import (
    BeliefSupersessionGraph,
    SupersessionCycleError,
    SupersessionEdge,
    SupersessionValidationError,
    format_utc_iso,
    record_supersession,
    resolve_active_belief,
)


def _future_iso(days: int = 30) -> str:
    return format_utc_iso(datetime.now(timezone.utc) + timedelta(days=days))


def _past_iso(days: int = 30) -> str:
    return format_utc_iso(datetime.now(timezone.utc) - timedelta(days=days))


class TestCounterfactualShapleyCredit:
    def test_exact_shapley_satisfies_efficiency_symmetry_and_null_player(self) -> None:
        dag, oracle, _ = build_canonical_skip_workflow()
        receipt = exact_interventional_shapley(dag, oracle)

        assert receipt.method == "exact"
        assert math.isclose(receipt.efficiency_gap, 0.0, abs_tol=1e-12)

        attrs = receipt.attributions
        assert math.isclose(attrs["causal_bottleneck"].shapley_value, 1.0, abs_tol=1e-12)
        assert math.isclose(
            attrs["helper_a"].shapley_value,
            attrs["helper_b"].shapley_value,
            abs_tol=1e-12,
        )
        assert math.isclose(attrs["helper_a"].shapley_value, 0.5, abs_tol=1e-12)
        assert math.isclose(attrs["redundant_bystander"].shapley_value, 0.0, abs_tol=1e-12)
        assert math.isclose(attrs["harmful_step"].shapley_value, -0.3, abs_tol=1e-12)

    def test_mc_shapley_and_dispatch_converge_near_exact(self) -> None:
        dag, oracle, _ = build_canonical_skip_workflow()
        exact = exact_interventional_shapley(dag, oracle)
        mc = amortized_antithetic_shapley(dag, oracle, num_pairs=512, seed=7)

        assert mc.method == "stratified_antithetic_mc"
        assert math.isclose(mc.efficiency_gap, 0.0, abs_tol=1e-12)
        for sid, exact_attr in exact.attributions.items():
            assert math.isclose(
                mc.attributions[sid].shapley_value,
                exact_attr.shapley_value,
                abs_tol=0.1,
            )

        dispatched = compute_interventional_shapley(dag, oracle, exact_threshold=10)
        assert dispatched.method == "exact"

    @pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
    def test_non_finite_values_rejected_fail_closed(self, bad_value: float) -> None:
        step = ExecutionStep(step_id="s1", organ_id="org.test", cost_ms=1.0, cost_usd=0.1)

        with pytest.raises(ValueError, match="finite"):
            ExecutionStep(step_id="bad", organ_id="org.test", cost_ms=bad_value)

        with pytest.raises(ValueError, match="finite"):
            ExecutionStep(step_id="bad", organ_id="org.test", cost_usd=bad_value)

        with pytest.raises(ValueError, match="finite"):
            value_oracle_from_table({"s1": bad_value})

        with pytest.raises(ValueError, match="finite"):
            exact_interventional_shapley([step], lambda _: bad_value)

        with pytest.raises(ValueError, match="finite"):
            amortized_antithetic_shapley([step], lambda _: bad_value, num_pairs=4)

        bad_receipt = ShapleyCreditReceipt(
            method="manual",
            num_steps=1,
            grand_coalition_value=0.0,
            empty_coalition_value=0.0,
            efficiency_gap=0.0,
            attributions={
                "s1": ShapleyStepAttribution(
                    step_id="s1",
                    organ_id="org.test",
                    shapley_value=bad_value,
                    std_error=0.0,
                    ci_low=bad_value,
                    ci_high=bad_value,
                    cost_ms=1.0,
                    cost_usd=0.1,
                    cost_penalty=0.0,
                    net_utility=bad_value,
                    net_utility_ci_low=bad_value,
                    net_utility_ci_high=bad_value,
                )
            },
            samples_used=1,
            seed=None,
        )

        with pytest.raises(ValueError, match="finite"):
            recommend_skip_candidates(bad_receipt, [step], emit_receipt=False)

        with pytest.raises(ValueError, match="finite"):
            audit_themis_consistency(
                bad_receipt,
                [{"active_steps": ["s1"], "outcome": 1.0}],
            )

    def test_cost_penalty_overflow_rejected_fail_closed(self) -> None:
        step = ExecutionStep(step_id="s1", organ_id="org.test", cost_usd=1e200)
        with pytest.raises(ValueError, match="finite"):
            exact_interventional_shapley([step], lambda _: 1.0, cost_weight_usd=1e200)

    def test_dag_rejects_self_loop_multi_hop_cycle_and_dangling_dependency(self) -> None:
        with pytest.raises(ValueError, match="cycle"):
            WorkflowExecutionDAG(
                [ExecutionStep(step_id="a", organ_id="o", dependencies=("a",))]
            )

        with pytest.raises(ValueError, match="cycle"):
            WorkflowExecutionDAG(
                [
                    ExecutionStep(step_id="a", organ_id="o", dependencies=("c",)),
                    ExecutionStep(step_id="b", organ_id="o", dependencies=("a",)),
                    ExecutionStep(step_id="c", organ_id="o", dependencies=("b",)),
                ]
            )

        with pytest.raises(ValueError, match="Unknown dependency"):
            WorkflowExecutionDAG(
                [ExecutionStep(step_id="a", organ_id="o", dependencies=("missing",))]
            )

    def test_themis_audit_and_skip_recommendations(self) -> None:
        dag, oracle, observations = build_canonical_skip_workflow()
        receipt = exact_interventional_shapley(dag, oracle)

        audit = audit_themis_consistency(receipt, observations, inflation_threshold=0.15)
        assert "redundant_bystander" in audit.flagged_bystanders
        assert not audit.consistent

        report = recommend_skip_candidates(receipt, dag, emit_receipt=False)
        skip_ids = {cand.step_id for cand in report.skip_candidates}
        assert {"redundant_bystander", "harmful_step"}.issubset(skip_ids)
        assert "causal_bottleneck" in report.protected_bottlenecks


class TestBeliefSupersessionGraph:
    def test_rejects_self_loop_and_multi_hop_cycle(self, tmp_path: Path) -> None:
        graph = BeliefSupersessionGraph(tmp_path / "dag.jsonl")
        expiry = _future_iso()

        with pytest.raises(SupersessionCycleError, match="Self-loop"):
            graph.add_edge("b1", "b1", reason="invalid self-loop", expiry_utc=expiry)

        graph.add_edge("b1", "b2", reason="v2 replaces v1", expiry_utc=expiry)
        graph.add_edge("b2", "b3", reason="v3 replaces v2", expiry_utc=expiry)

        with pytest.raises(SupersessionCycleError, match="Cycle detected"):
            graph.add_edge("b3", "b1", reason="cycle back", expiry_utc=expiry)

    def test_rejects_missing_reason_and_naive_expiry(self, tmp_path: Path) -> None:
        graph = BeliefSupersessionGraph(tmp_path / "dag.jsonl")

        with pytest.raises(SupersessionValidationError, match="reason"):
            graph.add_edge("b1", "b2", reason="   ", expiry_utc=_future_iso())

        with pytest.raises(SupersessionValidationError, match="timezone"):
            graph.add_edge("b1", "b2", reason="bad tz", expiry_utc="2030-01-01T00:00:00")

        with pytest.raises(SupersessionValidationError, match="ISO-8601"):
            SupersessionEdge.from_dict(
                {
                    "belief_id": "b1",
                    "superseded_by": "b2",
                    "reason": "date only",
                    "expiry_utc": "2030-01-01",
                }
            )

    def test_chain_resolution_and_expiry_reactivation(self, tmp_path: Path) -> None:
        dag_path = tmp_path / "dag.jsonl"
        record_supersession(
            "b1",
            "b2",
            reason="step 1",
            expiry_utc=_future_iso(10),
            dag_path=dag_path,
        )
        record_supersession(
            "b2",
            "b3",
            reason="step 2",
            expiry_utc=_past_iso(1),
            dag_path=dag_path,
        )

        # b1 -> b2 is active, b2 -> b3 is expired, so active belief stops at b2.
        assert resolve_active_belief("b1", dag_path=dag_path) == "b2"
        detail = BeliefSupersessionGraph(dag_path).resolve_detail("b1")
        assert detail.chain == ("b1", "b2")
        assert len(detail.active_edges_followed) == 1
        assert len(detail.expired_edges_encountered) == 1

    def test_quarantines_corrupt_and_cyclic_persisted_lines(self, tmp_path: Path) -> None:
        dag_path = tmp_path / "dag.jsonl"
        valid_edge = {
            "belief_id": "b1",
            "superseded_by": "b2",
            "reason": "valid",
            "expiry_utc": _future_iso(10),
        }
        cyclic_edge = {
            "belief_id": "b2",
            "superseded_by": "b1",
            "reason": "persisted cycle",
            "expiry_utc": _future_iso(10),
        }
        dag_path.write_text(
            "\n".join(
                [
                    json.dumps(valid_edge),
                    "{not-valid-json",
                    json.dumps(cyclic_edge),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        graph = BeliefSupersessionGraph(dag_path)
        loaded = graph.load()
        assert len(loaded.edges) == 1
        assert len(loaded.quarantined) == 2

        quarantined = graph.quarantine_corrupt()
        assert len(quarantined) == 2
        assert graph.quarantine_path.is_file()
