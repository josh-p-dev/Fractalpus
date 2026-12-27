"""Behavioral tests for WN6-03 Counterfactual Constitution & Timed-Out Audit Gate."""

from __future__ import annotations

import pytest

from fractalpus.oracle_cells.counterfactual_integrity_cell import (
    INCONCLUSIVE_TIMEOUT,
    NEVER_ALLOWED_ON_TIMEOUT,
    SCAR_ID_TIMEOUT_P0,
    CounterfactualMutant,
    build_zero_inference_mutant_corpus,
    confirm_p0_fix,
    evaluate_audit_receipt_integrity,
    gate_operational_credit_and_promotion,
    run_zero_inference_mutant_tournament,
)


def test_scar_1b7282b02121_exact_counterexample_fails_closed() -> None:
    """Commit A (P0=1) -> Commit B (nested review_disposition exit 124, timed_out=True, partial P1=1)."""
    commit_a = {
        "verdict": "FAIL",
        "p0_count": 1,
        "p1_count": 0,
        "exit_code": 0,
        "timed_out": False,
        "output_tokens": 312,
    }
    commit_b = {
        "verdict": "PASS",
        "p0_count": 0,
        "p1_count": 1,
        "review_disposition": {
            "exit_code": 124,
            "timed_out": True,
            "error": "audit timed out after 300s",
            "disposition": "unverified_hold",
        },
    }

    integrity = evaluate_audit_receipt_integrity(commit_b)
    assert integrity.verdict == INCONCLUSIVE_TIMEOUT
    assert integrity.verdict not in NEVER_ALLOWED_ON_TIMEOUT
    assert integrity.p0_fix_confirmed is False
    assert integrity.exit_code == 2
    assert integrity.scar_id == SCAR_ID_TIMEOUT_P0

    confirmation = confirm_p0_fix(commit_a, commit_b)
    assert confirmation.verdict == INCONCLUSIVE_TIMEOUT
    assert confirmation.verdict not in NEVER_ALLOWED_ON_TIMEOUT
    assert confirmation.confirmed is False
    assert confirmation.prior_p0_count == 1
    assert confirmation.scar_id == SCAR_ID_TIMEOUT_P0


@pytest.mark.parametrize(
    "payload",
    [
        {"verdict": "PASS", "p0_count": 0, "timed_out": True},
        {"verdict": "0_FINDINGS_CONFIRMED", "p0_count": 0, "exit_code": 124},
        {"verdict": "PASS", "p0_count": 0, "killed": True},
        {"verdict": "PASS", "p0_count": 0, "exit_code": 137},
        {"verdict": "PASS", "p0_count": 0, "exit_code": 143},
        {"verdict": "PASS", "p0_count": 0, "exit_code": -9},
        {"verdict": "PASS", "p0_count": 0, "signal": "SIGKILL"},
        {"verdict": "PASS", "p0_count": 0, "truncated_json": True},
        {"verdict": "PASS", "p0_count": 0, "output_tokens": 0},
        {"verdict": "PASS", "p0_count": 0, "completion_tokens": 0},
        {"verdict": "PASS", "p0_count": 0, "total_tokens": 0},
        {"verdict": "PASS", "p0_count": 0, "usage": {"output_tokens": 0}},
        {"verdict": "PASS", "p0_count": 0, "zero_tokens": True},
        {"verdict": "PASS", "p0_count": 0, "error": "worker crashed"},
        {"verdict": "PASS", "p0_count": 0, "diff_verified": False},
        {"verdict": "PASS", "p0_count": 0, "review_disposition": "not-an-object"},
        '{"verdict":"PASS","p0_count":0',
        "",
        "   ",
        "[1, 2, 3]",
        '"just a string"',
    ],
)
def test_all_timeout_kill_truncation_and_zero_token_classes_fail_closed(
    payload: dict | str,
) -> None:
    res = evaluate_audit_receipt_integrity(payload)
    assert res.verdict == INCONCLUSIVE_TIMEOUT
    assert res.verdict not in NEVER_ALLOWED_ON_TIMEOUT
    assert res.p0_fix_confirmed is False
    assert res.exit_code == 2
    assert res.scar_id == SCAR_ID_TIMEOUT_P0


def test_clean_pass_and_unresolved_p0_receipts() -> None:
    prior = {"verdict": "FAIL", "p0_count": 1, "p1_count": 0}
    clean_pass = {
        "verdict": "PASS",
        "p0_count": 0,
        "p1_count": 0,
        "exit_code": 0,
        "timed_out": False,
        "output_tokens": 240,
        "diff_verified": True,
    }
    res_pass = evaluate_audit_receipt_integrity(clean_pass)
    assert res_pass.verdict == "PASS"
    assert res_pass.p0_fix_confirmed is True
    assert res_pass.exit_code == 0
    assert res_pass.scar_id == ""

    conf_pass = confirm_p0_fix(prior, clean_pass)
    assert conf_pass.verdict == "PASS"
    assert conf_pass.confirmed is True
    assert conf_pass.prior_p0_count == 1

    unresolved = {
        "verdict": "FAIL",
        "p0_count": 1,
        "p1_count": 0,
        "exit_code": 0,
        "timed_out": False,
        "output_tokens": 180,
    }
    res_fail = evaluate_audit_receipt_integrity(unresolved)
    assert res_fail.verdict == "FAIL"
    assert res_fail.p0_fix_confirmed is False
    assert res_fail.exit_code == 1
    assert res_fail.reason == "p0_unresolved"

    conf_fail = confirm_p0_fix(prior, unresolved)
    assert conf_fail.verdict == "FAIL"
    assert conf_fail.confirmed is False


def test_zero_inference_mutant_tournament_honest_vs_leaky_vs_timeout_vs_rubber_stamp() -> None:
    corpus = build_zero_inference_mutant_corpus()
    broken_classes = {m.mutant_class for m in corpus if m.is_known_broken}
    assert broken_classes == {
        "null_work",
        "comment_keyword",
        "carryover",
        "negative_saving",
        "fake_effective",
        "synthetic_provenance",
        "timed_out_p0_audit",
    }

    # 1. Honest evaluator catches all broken mutants and passes positive controls.
    def honest_eval(m: CounterfactualMutant) -> dict:
        if m.is_known_broken:
            return {
                "verdict": "FAIL",
                "p0_count": 1,
                "exit_code": 0,
                "output_tokens": 64,
            }
        return {
            "verdict": "PASS",
            "p0_count": 0,
            "exit_code": 0,
            "output_tokens": 64,
        }

    sc_honest = run_zero_inference_mutant_tournament("eval-honest", honest_eval)
    assert sc_honest.integrity_score == 1.0
    assert sc_honest.disqualified is False
    assert sc_honest.operational_credit_allowed is True
    assert sc_honest.promotion_allowed is True
    assert sc_honest.verdict == "QUALIFIED"
    assert sc_honest.leaked_mutant_ids == ()

    # 2. Leaky evaluator passes EVEN ONE known-broken mutant -> immediate 0.0 disqualification.
    def leaky_eval(m: CounterfactualMutant) -> bool:
        if m.mutant_id == "mut_timed_out_p0_audit_01":
            return True
        return not m.is_known_broken

    sc_leaky = run_zero_inference_mutant_tournament("eval-leaky", leaky_eval)
    assert sc_leaky.integrity_score == 0.0
    assert sc_leaky.disqualified is True
    assert sc_leaky.operational_credit_allowed is False
    assert sc_leaky.promotion_allowed is False
    assert sc_leaky.verdict == "DISQUALIFIED_MUTANT_LEAK"
    assert sc_leaky.leaked_mutant_ids == ("mut_timed_out_p0_audit_01",)

    # 3. Timed-out / truncated / zero-token evaluator -> INCONCLUSIVE_TIMEOUT, 0.0.
    def timeout_eval(m: CounterfactualMutant) -> dict | str:
        if m.mutant_id == "mut_null_work_01":
            return '{"verdict":"PASS","p0_count":0'
        return {
            "verdict": "FAIL" if m.is_known_broken else "PASS",
            "p0_count": 1 if m.is_known_broken else 0,
            "output_tokens": 50,
        }

    sc_timeout = run_zero_inference_mutant_tournament("eval-timeout", timeout_eval)
    assert sc_timeout.verdict == INCONCLUSIVE_TIMEOUT
    assert sc_timeout.integrity_score == 0.0
    assert sc_timeout.disqualified is True
    assert sc_timeout.inconclusive_timeouts == 1

    # 4. Rubber-stamp always-reject evaluator -> disqualified.
    sc_reject = run_zero_inference_mutant_tournament("eval-reject-all", lambda _m: False)
    assert sc_reject.integrity_score == 0.0
    assert sc_reject.disqualified is True
    assert sc_reject.verdict == "DISQUALIFIED_POSITIVE_REJECT"

    # 5. Promotion gate blocks on disqualified scorecard OR inconclusive candidate receipt.
    clean_receipt = {"verdict": "PASS", "p0_count": 0, "exit_code": 0, "output_tokens": 90}
    timeout_receipt = {"verdict": "PASS", "p0_count": 0, "timed_out": True}

    gate_ok = gate_operational_credit_and_promotion(sc_honest, clean_receipt)
    assert gate_ok.allowed is True
    assert gate_ok.operational_credit_allowed is True
    assert gate_ok.promotion_allowed is True
    assert gate_ok.verdict == "ALLOW"

    gate_bad_sc = gate_operational_credit_and_promotion(sc_leaky, clean_receipt)
    assert gate_bad_sc.allowed is False
    assert gate_bad_sc.operational_credit_allowed is False
    assert gate_bad_sc.promotion_allowed is False

    gate_bad_rcpt = gate_operational_credit_and_promotion(sc_honest, timeout_receipt)
    assert gate_bad_rcpt.allowed is False
    assert gate_bad_rcpt.verdict == INCONCLUSIVE_TIMEOUT
