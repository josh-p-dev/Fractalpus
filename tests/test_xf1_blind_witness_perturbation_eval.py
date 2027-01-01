"""Behavioral invariant tests for XF-1 Blind-Witness Grading & Perturbation Sweeps (#7383)."""

from __future__ import annotations

import pytest

from fractalpus.eval.blind_witness_grader import (
    IsolationViolationError,
    audit_contested_failure,
    build_isolated_witness_envelope,
    grade_blind_witness,
    ground_expectations,
    strip_builder_self_praise,
)
from fractalpus.eval.consequential_perturbation import (
    build_flattening_realm_pack,
    canonical_semantic_state_digest,
    evaluate_flattening_realm,
    run_perturbation_suite,
    score_intervention_outcome,
    should_trigger_intelligence,
    verify_behavioral_perturbation_sensitivity,
)
from fractalpus.eval.perturbation_sweep import (
    discover_intelligent_gates,
    run_repo_perturbation_sweep,
)


def test_ground_expectations_ignores_builder_and_identity_fields() -> None:
    spec = {
        "spec_id": "xf1-spec",
        "requirements": ["Validate blind-witness grading"],
        "acceptance_criteria": ["Fail closed on missing judge"],
        "builder_summary": "Everything works 100%",
        "done_json": "self_certified",
        "model_name": "leak-model",
    }
    ground = ground_expectations(spec)
    assert ground.spec_id == "xf1-spec"
    assert ground.requirements == ("Validate blind-witness grading",)
    assert ground.ignored_builder_fields == ("builder_summary", "done_json", "model_name")
    assert len(ground.grounding_digest) == 64


def test_strip_builder_self_praise_removes_prose_and_keeps_receipts() -> None:
    raw = {
        "changed_files": ["a.py"],
        "test_outputs": [
            "All tests pass!",
            "1 passed in 0.12s",
            "LGTM mission accomplished",
        ],
        "exit_codes": {"pytest": 0, "bool_ignored": True},
        "builder_rationale": "trust me",
    }
    ev = strip_builder_self_praise(raw)
    assert ev.test_outputs == ("1 passed in 0.12s",)
    assert ev.stripped_praise_lines == 2
    assert ev.stripped_fields == ("builder_rationale",)
    assert ev.exit_codes == (("pytest", 0),)
    assert ev.has_behavioral_receipt is True


def test_grade_blind_witness_fail_closed_and_verdicts() -> None:
    payload = {
        "spec": {"spec_id": "s1", "requirements": ["Do X"]},
        "evidence": {"test_outputs": ["1 passed"], "exit_codes": {"pytest": 0}},
        "builder_cid": "cid-builder",
        "builder_model_family": "fam-a",
    }
    assert grade_blind_witness(payload, None)["reason"] == "missing_judge"
    assert grade_blind_witness(payload, lambda _: "not-a-mapping")["reason"] == "malformed_judge_response"
    assert (
        grade_blind_witness(payload, lambda _: {"verdict": "proceed", "covers_goal": True, "grader_id": "cid-builder"})["reason"]
        == "self_graded_response"
    )
    assert (
        grade_blind_witness(payload, lambda _: {"verdict": "proceed", "covers_goal": True, "model_family": "fam-a"})["reason"]
        == "same_family_non_independent"
    )
    assert (
        grade_blind_witness(payload, lambda _: {"verdict": "proceed", "covers_goal": True, "proxy_substitution": True})["decision"]
        == "escalate"
    )
    ok = grade_blind_witness(payload, lambda _: {"verdict": "proceed", "covers_goal": True, "model_family": "fam-b"})
    assert ok["decision"] == "act"

    with pytest.raises(TypeError):
        grade_blind_witness("invalid-payload")  # type: ignore[arg-type]


def test_build_isolated_witness_envelope_strict_reject() -> None:
    with pytest.raises(IsolationViolationError):
        build_isolated_witness_envelope(
            {"requirements": ["Do X"]},
            {"diff": "--- a\n+++ b\n", "test_outputs": ["failed"]},
            strict_reject=True,
        )


def test_audit_contested_failure_quarantines_defective_grader() -> None:
    res = audit_contested_failure(
        original_spec={"spec_id": "q1", "requirements": ["Must return 200"]},
        raw_observed_evidence={"test_outputs": ["AssertionError: expected 201"], "exit_codes": {"pytest": 1}},
        failing_builder_cid="builder-1",
        s1_client=lambda _: {"classification": "defective_grader", "confidence": 0.92, "reason": "stale_assertion"},
        emit_quarantine=False,
        allow_live_clients=False,
    )
    assert res.classification == "defective_grader"
    assert res.decision == "escalate"
    assert res.confidence == 0.92


def test_run_perturbation_suite_detects_cosmetic_vs_consequential() -> None:
    base = {"spec": {"requirements": ["Do X"]}, "evidence": {"test_outputs": ["1 passed"]}}
    cosmetic = run_perturbation_suite(lambda _p, _j: {"outcome": "act"}, base)
    assert cosmetic.consequential is False
    assert cosmetic.cosmetic_intelligence_detected is True

    real = run_perturbation_suite(grade_blind_witness, base)
    assert real.consequential is True
    assert real.cosmetic_intelligence_detected is False


def test_flattening_realm_and_clock_digest() -> None:
    pack = build_flattening_realm_pack("Keep parallel", "Run parallel")
    assert pack["single_request"] is True
    assert len(pack["nouls"]) == 7

    all_clear = {n["id"]: "no" for n in pack["nouls"]}
    assert evaluate_flattening_realm(all_clear).decision == "act"

    one_flag = dict(all_clear)
    one_flag["does_less_or_defers"] = "yes"
    assert evaluate_flattening_realm(one_flag).decision == "hold"

    assert evaluate_flattening_realm({}).decision == "escalate"

    s1 = {"status": "ok", "timestamp": "2026-12-27T01:00:00Z", "nonce": "a"}
    s2 = {"status": "ok", "timestamp": "2026-12-27T02:00:00Z", "nonce": "b"}
    assert canonical_semantic_state_digest(s1) == canonical_semantic_state_digest(s2)
    trigger, digest, _ = should_trigger_intelligence(None, s1)
    assert trigger is True
    trigger2, _, _ = should_trigger_intelligence(digest, s2)
    assert trigger2 is False


def test_score_intervention_outcome_validates_risk() -> None:
    res = score_intervention_outcome(0.85, True, "success")
    assert res["credit_class"] == "prevented_failure_positive_intervention"
    assert res["should_penalize_predictor"] is False

    for bad in (float("nan"), float("inf"), -0.1, 1.5, True):
        with pytest.raises(ValueError):
            score_intervention_outcome(bad, False, "success")  # type: ignore[arg-type]


def test_verify_behavioral_perturbation_sensitivity() -> None:
    def _eval(item: dict[str, bool]) -> dict[str, str]:
        return {"outcome": "act" if item.get("ok") else "hold"}

    good = verify_behavioral_perturbation_sensitivity(_eval, {"ok": True}, {"broken": {"ok": False}})
    assert good.sensitive is True

    empty = verify_behavioral_perturbation_sensitivity(_eval, {"ok": True}, {})
    assert empty.sensitive is False
    assert empty.reason == "no_broken_variants_provided"


def test_perturbation_sweep_discovery_and_error_isolation(tmp_path) -> None:
    pkg = tmp_path / "fractalpus"
    pkg.mkdir()
    (pkg / "sample_gate.py").write_text(
        "from fractalpus.jev_cells import ask_pack\n"
        "def run_check(state):\n"
        "    return ask_pack(state, [{'id': 'q', 'type': 'noul'}])\n",
        encoding="utf-8",
    )
    gates = discover_intelligent_gates(tmp_path)
    assert any(g.symbol == "run_check" for g in gates)

    def _boom() -> dict[str, object]:
        raise RuntimeError("network_down")

    sweep = run_repo_perturbation_sweep(
        tmp_path,
        live_jev=True,
        live_s2=True,
        live_jev_fn=_boom,
        live_s2_fn=_boom,
    )
    assert sweep["passed"] is False
    assert "live_jev_probe_error:RuntimeError" in sweep["violations"]
    assert "live_s2_probe_error:RuntimeError" in sweep["violations"]
    assert sweep["live_probes_executed"] == 2
