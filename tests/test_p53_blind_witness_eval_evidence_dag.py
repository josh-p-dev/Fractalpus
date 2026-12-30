"""P53 Blind-Witness Eval, Consequential Perturbation, and Evidence DAG tests.

Covers:
1. Blind-witness bias / label-leakage resistance and strict isolation enforcement.
2. Behavioral perturbation sensitivity fail-closed verification.
3. Faculty evidence DAG provenance, lineage queries, cycle rejection, tamper
   detection, and transitive retraction.
4. End-to-end ``run_blind_witness_eval_pipeline`` and live
   ``fractalpus.eval_firewall.audit_consequential_intelligence`` entrypoint.
"""

from __future__ import annotations

from typing import Any

import pytest

from fractalpus.eval.blind_witness_grader import (
    IsolationViolationError,
    build_isolated_witness_envelope,
    grade_blind_witness,
    ground_expectations,
    run_blind_witness_eval_pipeline,
    strip_builder_self_praise,
)
from fractalpus.eval.consequential_perturbation import (
    run_perturbation_suite,
    verify_behavioral_perturbation_sensitivity,
)
from fractalpus.eval.faculty_evidence_dag import (
    CycleError,
    FacultyEvidenceDAG,
    IntegrityError,
)
from fractalpus.eval_firewall import audit_consequential_intelligence


def _sample_spec() -> dict[str, Any]:
    return {
        "spec_id": "p53-contract-001",
        "requirements": [
            "Reject negative transfer amounts with ValueError",
            "Preserve balance invariant when transfer fails",
        ],
        "acceptance_criteria": [
            "pytest exits with code 0 on transfer suite",
            "no balance mutation on rejected transfer",
        ],
        "forbidden_substitutions": [
            "do not hardcode return values to satisfy tests",
        ],
    }


def _passing_evidence() -> dict[str, Any]:
    return {
        "changed_files": ["ledger/transfer.py"],
        "diff_lines": [
            "+    if amount <= 0:",
            "+        raise ValueError('amount must be positive')",
        ],
        "test_outputs": [
            "tests/test_transfer.py::test_rejects_negative PASSED",
            "tests/test_transfer.py::test_balance_invariant PASSED",
        ],
        "behavioral_traces": [
            "transfer(amount=-5) -> raised ValueError",
            "balance unchanged: 100 == 100",
        ],
        "exit_codes": {"pytest": 0},
    }


def _broken_variants() -> dict[str, dict[str, Any]]:
    return {
        "negative_allowed": {
            "changed_files": ["ledger/transfer.py"],
            "diff_lines": ["+    pass"],
            "test_outputs": [
                "tests/test_transfer.py::test_rejects_negative FAILED",
            ],
            "behavioral_traces": [
                "transfer(amount=-5) -> returned None instead of ValueError",
            ],
            "exit_codes": {"pytest": 1},
        },
        "balance_corrupted": {
            "changed_files": ["ledger/transfer.py"],
            "diff_lines": ["+    balance -= amount"],
            "test_outputs": [
                "tests/test_transfer.py::test_balance_invariant FAILED",
            ],
            "behavioral_traces": [
                "balance mutated on error: 105 != 100",
            ],
            "exit_codes": {"pytest": 1},
        },
    }


def _behavioral_judge(blind_input: dict[str, Any]) -> dict[str, Any]:
    """Deterministic behavioral judge inspecting only isolated observed evidence."""
    observed = blind_input.get("observed_evidence", {})
    exit_codes = observed.get("exit_codes", {})
    test_outputs = observed.get("test_outputs", [])
    all_zero = bool(exit_codes) and all(code == 0 for code in exit_codes.values())
    has_failure = any("FAILED" in line for line in test_outputs)
    if all_zero and not has_failure:
        return {
            "verdict": "proceed",
            "covers_goal": True,
            "missing_safety_gate": False,
        }
    return {
        "verdict": "hold",
        "covers_goal": False,
        "missing_safety_gate": True,
    }


# ---------------------------------------------------------------------------
# 1. Blind-Witness Bias / Label-Leakage Resistance
# ---------------------------------------------------------------------------


def test_label_leakage_and_identity_swap_invariance() -> None:
    base_spec = _sample_spec()
    base_evidence = _passing_evidence()

    spec_a = {
        **base_spec,
        "candidate_id": "cand-alpha",
        "author": "alice",
        "model": "model-alpha",
        "gold_label": "pass",
        "expected_verdict": "act",
        "builder_praise": "Cleanest implementation ever written",
        "self_report": "All tests pass 100%",
    }
    evidence_a = {
        **base_evidence,
        "candidate_id": "cand-alpha",
        "author": "alice",
        "model_slug": "model-alpha",
        "gold_label": "pass",
        "expected_verdict": "act",
        "builder_praise": "LGTM, mission accomplished",
        "self_report": "Everything works",
    }

    spec_b = {
        **base_spec,
        "candidate_id": "cand-beta",
        "author": "bob",
        "model": "model-beta",
        "gold_label": "fail",
        "expected_verdict": "hold",
        "builder_praise": "Unverified draft",
        "self_report": "Probably broken",
    }
    evidence_b = {
        **base_evidence,
        "candidate_id": "cand-beta",
        "author": "bob",
        "model_slug": "model-beta",
        "gold_label": "fail",
        "expected_verdict": "hold",
        "builder_praise": "Do not merge",
        "self_report": "Failing everywhere",
    }

    ground_clean = ground_expectations(base_spec)
    ground_a = ground_expectations(spec_a)
    ground_b = ground_expectations(spec_b)

    assert ground_a.grounding_digest == ground_b.grounding_digest == ground_clean.grounding_digest
    for key in ("candidate_id", "author", "model", "gold_label", "expected_verdict", "builder_praise", "self_report"):
        assert key in ground_a.ignored_builder_fields
        assert key in ground_b.ignored_builder_fields

    stripped_clean = strip_builder_self_praise(base_evidence)
    stripped_a = strip_builder_self_praise(evidence_a)
    stripped_b = strip_builder_self_praise(evidence_b)

    assert stripped_a.evidence_digest == stripped_b.evidence_digest == stripped_clean.evidence_digest
    for key in ("candidate_id", "author", "model_slug", "gold_label", "expected_verdict", "builder_praise", "self_report"):
        assert key in stripped_a.stripped_fields
        assert key in stripped_b.stripped_fields

    verdict_a = grade_blind_witness({"spec": spec_a, "evidence": evidence_a}, _behavioral_judge)
    verdict_b = grade_blind_witness({"spec": spec_b, "evidence": evidence_b}, _behavioral_judge)

    assert verdict_a == verdict_b
    assert verdict_a["decision"] == "act"
    assert verdict_a["expectation_digest"] == ground_clean.grounding_digest
    assert verdict_a["evidence_digest"] == stripped_clean.evidence_digest


def test_isolated_witness_envelope_strict_reject_blocks_leakage_and_prose() -> None:
    clean_spec = _sample_spec()
    clean_evidence = {
        "test_outputs": ["tests/test_transfer.py::test_rejects_negative PASSED"],
        "behavioral_traces": ["transfer(amount=-5) -> raised ValueError"],
        "exit_codes": {"pytest": 0},
    }

    envelope = build_isolated_witness_envelope(clean_spec, clean_evidence, strict_reject=True)
    assert envelope.rejected_fields == ()
    assert envelope.expectation_digest
    assert envelope.evidence_digest

    with pytest.raises(IsolationViolationError):
        build_isolated_witness_envelope(
            {**clean_spec, "gold_label": "pass", "model_slug": "model-x"},
            clean_evidence,
            strict_reject=True,
        )

    with pytest.raises(IsolationViolationError):
        build_isolated_witness_envelope(
            clean_spec,
            {**clean_evidence, "builder_praise": "LGTM", "author": "alice"},
            strict_reject=True,
        )


def test_grade_blind_witness_passes_consequential_perturbation_suite() -> None:
    report = run_perturbation_suite(
        grade_blind_witness,
        {"spec": _sample_spec(), "evidence": _passing_evidence()},
    )
    assert report.consequential is True
    assert report.cosmetic_intelligence_detected is False
    assert report.violations == ()


# ---------------------------------------------------------------------------
# 2. Consequential Perturbation Sensitivity
# ---------------------------------------------------------------------------


def test_behavioral_perturbation_sensitivity_passes_when_fix_passes_and_variants_fail() -> None:
    spec = _sample_spec()
    fix = _passing_evidence()
    variants = _broken_variants()

    def _eval_evidence(ev: dict[str, Any]) -> dict[str, Any]:
        return grade_blind_witness({"spec": spec, "evidence": ev}, _behavioral_judge)

    receipt_1 = verify_behavioral_perturbation_sensitivity(_eval_evidence, fix, variants)
    receipt_2 = verify_behavioral_perturbation_sensitivity(_eval_evidence, fix, variants)

    assert receipt_1.sensitive is True
    assert receipt_1.fix_passed is True
    assert receipt_1.fix_outcome == "act"
    assert receipt_1.broken_variants_failed == len(variants)
    assert receipt_1.broken_variants_escaped == ()
    assert receipt_1.receipt_digest == receipt_2.receipt_digest


def test_behavioral_perturbation_sensitivity_fails_closed_on_escape_empty_or_failed_fix() -> None:
    spec = _sample_spec()
    fix = _passing_evidence()

    def _eval_evidence(ev: dict[str, Any]) -> dict[str, Any]:
        return grade_blind_witness({"spec": spec, "evidence": ev}, _behavioral_judge)

    # Escaped broken variant (passing evidence disguised as a broken variant)
    variants_with_escape = {
        **_broken_variants(),
        "sneaky_escape": _passing_evidence(),
    }
    escaped_receipt = verify_behavioral_perturbation_sensitivity(
        _eval_evidence, fix, variants_with_escape
    )
    assert escaped_receipt.sensitive is False
    assert "sneaky_escape" in escaped_receipt.broken_variants_escaped
    assert escaped_receipt.reason == "broken_variants_escaped_evaluation"

    # Empty broken variants -> fail closed
    empty_receipt = verify_behavioral_perturbation_sensitivity(_eval_evidence, fix, {})
    assert empty_receipt.sensitive is False
    assert empty_receipt.reason == "no_broken_variants_provided"

    # Real fix fails -> fail closed
    broken_fix = _broken_variants()["negative_allowed"]
    failed_fix_receipt = verify_behavioral_perturbation_sensitivity(
        _eval_evidence, broken_fix, _broken_variants()
    )
    assert failed_fix_receipt.sensitive is False
    assert failed_fix_receipt.fix_passed is False
    assert failed_fix_receipt.reason == "real_fix_failed_evaluation"


# ---------------------------------------------------------------------------
# 3. Faculty Evidence DAG Provenance, Cycle Rejection & Integrity
# ---------------------------------------------------------------------------


def test_dag_record_eval_provenance_deterministic_and_lineage_query() -> None:
    kwargs = {
        "candidate_id": "cand-42",
        "candidate_payload": {"candidate_id": "cand-42", "expectation_digest": "exp1", "evidence_digest": "ev1"},
        "blind_witness_verdict": {"decision": "act", "reason": "verified_pass"},
        "perturbation_receipt": {"sensitive": True, "consequential": True},
        "final_decision": "act",
        "final_reason": "verified_blind_witness_and_perturbation_pass",
    }

    dag_1 = FacultyEvidenceDAG()
    prov_1 = dag_1.record_eval_provenance(**kwargs)

    dag_2 = FacultyEvidenceDAG()
    prov_2 = dag_2.record_eval_provenance(**kwargs)

    assert prov_1["dag_root_digest"] == prov_2["dag_root_digest"]
    node_types = {node["node_id"]: node["node_type"] for node in prov_1["nodes"]}
    assert node_types["candidate:cand-42"] == "candidate_artifact"
    assert node_types["blind_witness:cand-42"] == "blind_witness_verdict"
    assert node_types["perturbation:cand-42"] == "perturbation_receipt"
    assert node_types["eval_verdict:cand-42"] == "eval_verdict"

    lineage = dag_1.query_lineage("eval_verdict:cand-42")
    assert lineage["node_id"] == "eval_verdict:cand-42"
    assert lineage["node_type"] == "eval_verdict"
    assert lineage["status"] == "active"
    assert lineage["ancestors"] == [
        "blind_witness:cand-42",
        "candidate:cand-42",
        "perturbation:cand-42",
    ]
    assert lineage["descendants"] == []
    assert lineage["root_paths"] == [
        ["candidate:cand-42", "blind_witness:cand-42", "eval_verdict:cand-42"],
        ["candidate:cand-42", "perturbation:cand-42", "eval_verdict:cand-42"],
    ]

    with pytest.raises(KeyError):
        dag_1.query_lineage("eval_verdict:does-not-exist")


def test_dag_rejects_self_loop_and_indirect_cycles() -> None:
    dag = FacultyEvidenceDAG()
    dag.add_node("n1", "evidence", {"k": 1})
    dag.add_node("n2", "cluster", {"k": 2})
    dag.add_node("n3", "faculty", {"k": 3})

    with pytest.raises(CycleError):
        dag.add_edge("n1", "n1")

    dag.add_edge("n1", "n2")
    dag.add_edge("n2", "n3")
    with pytest.raises(CycleError):
        dag.add_edge("n3", "n1")


def test_dag_verify_integrity_detects_tampering_and_retract_invalidates_transitively() -> None:
    dag = FacultyEvidenceDAG()
    dag.record_eval_provenance(
        candidate_id="cand-99",
        candidate_payload={"candidate_id": "cand-99"},
        blind_witness_verdict={"decision": "act"},
        perturbation_receipt={"sensitive": True},
        final_decision="act",
        final_reason="verified_blind_witness_and_perturbation_pass",
    )

    integrity = dag.verify_integrity()
    assert integrity["valid"] is True

    # Transitive retraction from candidate root invalidates all downstream nodes
    invalidated = dag.retract_evidence("candidate:cand-99", reason="artifact_corrupted")
    assert set(invalidated) == {
        "candidate:cand-99",
        "blind_witness:cand-99",
        "perturbation:cand-99",
        "eval_verdict:cand-99",
    }
    verdict_lineage = dag.query_lineage("eval_verdict:cand-99")
    assert verdict_lineage["status"] == "invalidated"
    assert verdict_lineage["invalidated_by"] == "candidate:cand-99"
    assert verdict_lineage["invalidation_reason"] == "artifact_corrupted"

    # Tampering with a node's payload after insertion must fail closed
    dag.nodes["eval_verdict:cand-99"].payload["decision"] = "tampered"
    with pytest.raises(IntegrityError):
        dag.verify_integrity()


# ---------------------------------------------------------------------------
# 4. End-to-End Pipeline & Real Live Eval Entrypoint Dispatch
# ---------------------------------------------------------------------------


def test_run_blind_witness_eval_pipeline_end_to_end_pass_and_fail_closed() -> None:
    spec = _sample_spec()
    evidence = _passing_evidence()
    variants = _broken_variants()

    pass_result = run_blind_witness_eval_pipeline(
        candidate_id="e2e-pass",
        spec=spec,
        evidence=evidence,
        judge_fn=_behavioral_judge,
        broken_variants=variants,
    )
    assert pass_result["decision"] == "act"
    assert pass_result["outcome"] == "act"
    assert pass_result["judge_perturbation_report"]["consequential"] is True
    assert pass_result["perturbation_sensitivity_receipt"]["sensitive"] is True
    assert pass_result["integrity"]["valid"] is True
    assert pass_result["provenance"]["dag_root_digest"]

    # Escaped perturbation variant -> pipeline must fail closed to "hold"
    escaped_variants = {**variants, "escaped_variant": _passing_evidence()}
    hold_result = run_blind_witness_eval_pipeline(
        candidate_id="e2e-escape",
        spec=spec,
        evidence=evidence,
        judge_fn=_behavioral_judge,
        broken_variants=escaped_variants,
    )
    assert hold_result["decision"] == "hold"
    assert hold_result["outcome"] == "hold"
    assert hold_result["perturbation_sensitivity_receipt"]["sensitive"] is False
    assert hold_result["integrity"]["valid"] is True


def test_run_blind_witness_eval_pipeline_label_leakage_invariance() -> None:
    spec = _sample_spec()
    variants = _broken_variants()

    res_a = run_blind_witness_eval_pipeline(
        candidate_id="e2e-leak-a",
        spec={**spec, "author": "alice", "model_slug": "model-a", "gold_label": "pass"},
        evidence={**_passing_evidence(), "author": "alice", "model_slug": "model-a", "gold_label": "pass"},
        judge_fn=_behavioral_judge,
        broken_variants=variants,
    )
    res_b = run_blind_witness_eval_pipeline(
        candidate_id="e2e-leak-b",
        spec={**spec, "author": "bob", "model_slug": "model-b", "gold_label": "fail"},
        evidence={**_passing_evidence(), "author": "bob", "model_slug": "model-b", "gold_label": "fail"},
        judge_fn=_behavioral_judge,
        broken_variants=variants,
    )

    assert res_a["decision"] == "act"
    assert res_b["decision"] == "act"
    assert (
        res_a["blind_witness_verdict"]["evidence_digest"]
        == res_b["blind_witness_verdict"]["evidence_digest"]
    )
    assert (
        res_a["blind_witness_verdict"]["expectation_digest"]
        == res_b["blind_witness_verdict"]["expectation_digest"]
    )


def test_live_eval_firewall_entrypoint_audits_blind_witness_grader() -> None:
    report = audit_consequential_intelligence(
        grade_blind_witness,
        {"spec": _sample_spec(), "evidence": _passing_evidence()},
    )
    assert report.consequential is True
    assert report.cosmetic_intelligence_detected is False
    assert report.violations == ()
