"""Tests for counterfactual Shapley credit assignment and THEMIS auditing."""

from __future__ import annotations

import ast
import math
from pathlib import Path
import sys

import pytest

from fractalpus.consolidation.counterfactual_shapley_credit import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    ExecutionStep,
    SHAPLEY_RECEIPT_SCHEMA,
    SKIP_CANDIDATE_SCHEMA,
    SKIP_REPORT_SCHEMA,
    THEMIS_AUDIT_SCHEMA,
    WorkflowExecutionDAG,
    amortized_antithetic_shapley,
    audit_themis_consistency,
    build_canonical_skip_workflow,
    compute_interventional_shapley,
    exact_interventional_shapley,
    recommend_skip_candidates,
    value_oracle_from_table,
)

MODULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "fractalpus"
    / "consolidation"
    / "counterfactual_shapley_credit.py"
)


def _make_nonlinear_steps(n: int) -> list[ExecutionStep]:
    return [
        ExecutionStep(
            step_id=f"s{i}",
            organ_id=f"organ.{i}",
            cost_ms=10.0 * (i + 1),
            cost_usd=0.001 * (i + 1),
        )
        for i in range(n)
    ]


def _nonlinear_oracle(coalition: frozenset[str]) -> float:
    score = 0.0
    if "s0" in coalition:
        score += 0.6
    if "s1" in coalition and "s2" in coalition:
        score += 0.45
    if "s3" in coalition:
        score += 0.25
    if "s4" in coalition and "s5" in coalition:
        score += 0.3
    if "s6" in coalition:
        score -= 0.2
    # s7 is a null player in the 8-step test
    return score


def test_canonical_axioms_null_efficiency_symmetry() -> None:
    dag, oracle, _ = build_canonical_skip_workflow()
    receipt = exact_interventional_shapley(dag, oracle)

    assert receipt.schema_version == SHAPLEY_RECEIPT_SCHEMA
    assert receipt.method == "exact"
    assert receipt.num_steps == 5
    assert receipt.samples_used == 32
    assert receipt.seed is None
    assert receipt.confidence_level == 1.0

    # 1. Null-player axiom
    assert abs(receipt.attributions["redundant_bystander"].shapley_value) <= 1e-9

    # 2. Efficiency axiom
    total_phi = math.fsum(a.shapley_value for a in receipt.attributions.values())
    expected_total = receipt.grand_coalition_value - receipt.empty_coalition_value
    assert abs(total_phi - expected_total) <= 1e-9
    assert receipt.efficiency_gap <= 1e-12

    # 3. Symmetry axiom
    phi_a = receipt.attributions["helper_a"].shapley_value
    phi_b = receipt.attributions["helper_b"].shapley_value
    assert abs(phi_a - phi_b) <= 1e-9
    assert phi_a > 0.0

    # Exact std_error and CI collapse
    for attr in receipt.attributions.values():
        assert attr.std_error == 0.0
        assert attr.ci_low == attr.shapley_value
        assert attr.ci_high == attr.shapley_value


def test_stratified_antithetic_mc_8_step_and_dispatch_12_step() -> None:
    # 8-step non-linear workflow: exact vs stratified-antithetic MC
    steps_8 = _make_nonlinear_steps(8)
    exact = exact_interventional_shapley(steps_8, _nonlinear_oracle)
    mc_a = amortized_antithetic_shapley(
        steps_8, _nonlinear_oracle, num_pairs=512, seed=123
    )
    mc_b = amortized_antithetic_shapley(
        steps_8, _nonlinear_oracle, num_pairs=512, seed=123
    )

    assert mc_a.method == "stratified_antithetic_mc"
    assert mc_a.samples_used == 1024
    assert mc_a.seed == 123
    assert abs(mc_a.confidence_level - 0.95) < 1e-4
    assert mc_a.efficiency_gap <= 1e-9

    # Deterministic reproducibility
    assert mc_a.to_dict() == mc_b.to_dict()

    for sid, exact_attr in exact.attributions.items():
        mc_attr = mc_a.attributions[sid]
        err = abs(mc_attr.shapley_value - exact_attr.shapley_value)
        assert err <= 0.03, f"{sid}: error {err} exceeded 0.03"
        if mc_attr.std_error > 0.0:
            assert err <= 3.0 * mc_attr.std_error + 1e-9, (
                f"{sid}: error {err} exceeded 3*SE={3.0 * mc_attr.std_error}"
            )

    # 12-step workflow: compute_interventional_shapley dispatches to MC (|N| > 10)
    steps_12 = _make_nonlinear_steps(12)

    def oracle_12(coalition: frozenset[str]) -> float:
        base = _nonlinear_oracle(coalition)
        if "s8" in coalition:
            base += 0.35
        if "s9" in coalition and "s10" in coalition:
            base += 0.2
        if "s11" in coalition:
            base -= 0.15
        return base

    receipt_12 = compute_interventional_shapley(
        steps_12, oracle_12, exact_threshold=10, num_pairs=256, seed=77
    )
    assert receipt_12.method == "stratified_antithetic_mc"
    assert receipt_12.num_steps == 12
    assert receipt_12.efficiency_gap <= 1e-9
    assert receipt_12.samples_used == 512

    # Exact fails closed when |N| > max_exact_n
    with pytest.raises(ValueError, match="max_exact_n"):
        exact_interventional_shapley(steps_12, oracle_12, max_exact_n=10)


def test_themis_consistency_audit_bystander_and_reversal() -> None:
    dag, oracle, obs = build_canonical_skip_workflow()
    receipt = exact_interventional_shapley(dag, oracle)
    audit = audit_themis_consistency(receipt, obs, inflation_threshold=0.15)

    assert audit.schema_version == THEMIS_AUDIT_SCHEMA
    assert not audit.consistent
    assert "redundant_bystander" in audit.flagged_bystanders
    bystander_audit = audit.step_audits["redundant_bystander"]
    assert bystander_audit.bystander_inflated is True
    assert bystander_audit.observational_lift is not None
    assert bystander_audit.confounding_gap is not None
    assert bystander_audit.confounding_gap > 0.15

    # Sign reversal test using "steps" alias
    reversal_obs = [
        {"steps": ["harmful_step"], "outcome": 10.0},
        {"steps": ["causal_bottleneck"], "outcome": 0.0},
    ]
    reversal_audit = audit_themis_consistency(receipt, reversal_obs)
    assert "harmful_step" in reversal_audit.flagged_reversals
    assert reversal_audit.step_audits["harmful_step"].sign_reversed is True
    assert not reversal_audit.consistent


def test_recommend_skip_candidates_safety_and_contracts() -> None:
    dag, oracle, _ = build_canonical_skip_workflow()
    receipt = exact_interventional_shapley(dag, oracle)
    report = recommend_skip_candidates(receipt, dag, emit_receipt=False)

    assert report.schema_version == SKIP_REPORT_SCHEMA
    assert report.decision_contract["schema_version"] == DECISION_CONTRACT_SCHEMA
    assert report.decision_effect["schema_version"] == DECISION_EFFECT_SCHEMA
    assert report.decision_effect["claimed_state"] == "EFFECTIVE"
    assert report.decision_effect["behavioral_delta"]["changed"] is True

    by_id = {c.step_id: c for c in report.skip_candidates}
    assert "redundant_bystander" in by_id
    assert by_id["redundant_bystander"].schema_version == SKIP_CANDIDATE_SCHEMA
    assert by_id["redundant_bystander"].reason == "redundant_zero_credit"
    assert "harmful_step" in by_id
    assert by_id["harmful_step"].reason == "harmful_negative_credit"

    # Critical causal bottleneck and positive helpers are NEVER skippable
    assert "causal_bottleneck" not in by_id
    assert "causal_bottleneck" in report.protected_bottlenecks
    assert "helper_a" in report.protected_bottlenecks
    assert "helper_b" in report.protected_bottlenecks

    assert report.total_estimated_savings_ms == pytest.approx(140.0)
    assert report.total_estimated_savings_usd == pytest.approx(0.025)

    # Round-trip serialization check
    serialized = report.to_dict()
    assert serialized["schema_version"] == SKIP_REPORT_SCHEMA
    assert len(serialized["skip_candidates"]) == 2

    # Negative net utility branch when protect_positive_shapley=False
    high_cost_receipt = exact_interventional_shapley(
        dag, oracle, cost_weight_usd=200.0
    )
    cost_report = recommend_skip_candidates(
        high_cost_receipt,
        dag,
        protect_positive_shapley=False,
        emit_receipt=False,
    )
    cost_by_id = {c.step_id: c for c in cost_report.skip_candidates}
    # critical_protected is STILL protected even with huge cost penalty
    assert "causal_bottleneck" in cost_report.protected_bottlenecks
    assert cost_by_id["helper_a"].reason == "negative_net_utility"


def test_dag_validation_cycles_cascade_and_serialization() -> None:
    # Cycle detection fail-closed
    with pytest.raises(ValueError, match="cycle"):
        WorkflowExecutionDAG(
            [
                ExecutionStep("a", "org.a", dependencies=("b",)),
                ExecutionStep("b", "org.b", dependencies=("a",)),
            ]
        )

    # Self-loop fail-closed
    with pytest.raises(ValueError, match="cycle"):
        WorkflowExecutionDAG([ExecutionStep("a", "org.a", dependencies=("a",))])

    # Duplicate step_id fail-closed
    with pytest.raises(ValueError, match="Duplicate"):
        WorkflowExecutionDAG([ExecutionStep("a", "org.a"), ExecutionStep("a", "org.b")])

    # Unknown dependency fail-closed
    with pytest.raises(ValueError, match="Unknown dependency"):
        WorkflowExecutionDAG([ExecutionStep("a", "org.a", dependencies=("missing",))])

    # Empty step_id fail-closed
    with pytest.raises(ValueError, match="step_id"):
        ExecutionStep("", "org.a")

    # Cascade dependencies
    dag = WorkflowExecutionDAG(
        [
            ExecutionStep("a", "org.a"),
            ExecutionStep("b", "org.b", dependencies=("a",)),
            ExecutionStep("c", "org.c", dependencies=("b",)),
        ]
    )
    assert dag.topological_order() == ["a", "b", "c"]
    assert dag.effective_coalition(["b", "c"], cascade_dependencies=False) == frozenset(
        {"b", "c"}
    )
    assert dag.effective_coalition(["b", "c"], cascade_dependencies=True) == frozenset()
    assert dag.effective_coalition(["a", "c"], cascade_dependencies=True) == frozenset(
        {"a"}
    )
    assert dag.effective_coalition(
        ["a", "b", "c"], cascade_dependencies=True
    ) == frozenset({"a", "b", "c"})

    # DAG to_dict / from_dict round trip
    rebuilt = WorkflowExecutionDAG.from_dict(dag.to_dict())
    assert rebuilt.step_ids == dag.step_ids
    assert rebuilt.get_step("c").dependencies == ("b",)


def test_value_oracle_from_table_string_and_frozenset_keys() -> None:
    str_oracle = value_oracle_from_table({"": 0.0, "a": 1.0, "a,b": 3.5}, default=-1.0)
    assert str_oracle(frozenset()) == 0.0
    assert str_oracle(frozenset({"a"})) == 1.0
    assert str_oracle(frozenset({"b", "a"})) == 3.5
    assert str_oracle(frozenset({"c"})) == -1.0

    fs_oracle = value_oracle_from_table(
        {frozenset(): 0.5, frozenset({"x", "y"}): 2.0}, default=0.0
    )
    assert fs_oracle(frozenset()) == 0.5
    assert fs_oracle(frozenset({"x", "y"})) == 2.0
    assert fs_oracle(frozenset({"x"})) == 0.0


def test_pure_stdlib_imports_and_no_secrets_or_local_paths() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    stdlib_names = set(sys.stdlib_module_names)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib_names, f"Non-stdlib import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            # Allow only the lazy fail-open emitter import inside recommend_skip_candidates
            mod = node.module or ""
            top = mod.split(".")[0]
            if top == "fractalpus":
                assert mod == "fractalpus.octopus_ledger.emitter"
            else:
                assert top in stdlib_names, f"Non-stdlib import: {mod}"

    lowered = source.lower()
    for forbidden in ("ghp_", "github_pat_", "sk-", "aiza", "akia", "c:\\users\\", "d:\\"):
        assert forbidden not in lowered, f"Forbidden literal found: {forbidden}"
