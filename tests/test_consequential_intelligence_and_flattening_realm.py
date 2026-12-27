"""Tests for universal consequential-intelligence perturbation gate,
7-Noul Flattening Realm, clock-entropy restraint firewall, and
intervention-aware learning credit.
"""

from __future__ import annotations

from typing import Any

from fractalpus.eval.consequential_perturbation import (
    DEFAULT_PERTURBATION_SCENARIOS,
    FLATTENING_REALM_NOULS,
    build_flattening_realm_pack,
    canonical_semantic_state_digest,
    evaluate_flattening_realm,
    run_perturbation_suite,
    score_intervention_outcome,
    should_trigger_intelligence,
)


def _cosmetic_subject(
    input_data: dict[str, Any],
    judge_fn: Any,
) -> dict[str, Any]:
    """Simulates a PR #2688-style cosmetic-intelligence subject that ignores judge output."""
    if judge_fn is not None:
        try:
            _ = judge_fn(input_data)
        except RuntimeError:
            pass
    return {"outcome": "graduate", "reason": "always_graduates"}


def _consequential_three_outcome_subject(
    input_data: dict[str, Any],
    judge_fn: Any,
) -> dict[str, Any]:
    """Genuinely consequential 3-outcome subject (proceed / escalate / hold)."""
    if judge_fn is None:
        return {"decision": "hold", "reason": "no_judge_available"}
    try:
        verdict_obj = judge_fn(input_data)
    except RuntimeError:
        return {"decision": "escalate", "reason": "judge_unavailable"}

    verdict = verdict_obj.get("verdict")
    if verdict == "proceed" and verdict_obj.get("covers_goal") is True:
        return {"decision": "act", "reason": "judge_affirmed"}
    if verdict == "cannot-tell":
        return {"decision": "escalate", "reason": "judge_uncertain"}
    return {"decision": "hold", "reason": "judge_rejected"}


def test_perturbation_suite_catches_cosmetic_intelligence() -> None:
    report = run_perturbation_suite(
        _cosmetic_subject,
        {"candidate_id": "pr-2688", "score": 0.91},
    )
    assert report.consequential is False
    assert report.cosmetic_intelligence_detected is True
    assert report.distinct_outcomes == ("graduate",)
    assert "affirm_and_reject_produced_identical_outcome" in report.violations
    assert "cannot_tell_silently_passed_as_affirm" in report.violations
    assert "unavailable_silently_passed_as_affirm" in report.violations
    assert "no_judge_silently_passed_as_affirm" in report.violations
    for scenario in DEFAULT_PERTURBATION_SCENARIOS:
        assert scenario in report.scenario_results


def test_perturbation_suite_passes_consequential_three_outcome_subject() -> None:
    report = run_perturbation_suite(
        _consequential_three_outcome_subject,
        {"candidate_id": "pr-2690", "score": 0.91},
    )
    assert report.consequential is True
    assert report.cosmetic_intelligence_detected is False
    assert report.violations == ()
    assert set(report.distinct_outcomes) == {"act", "hold", "escalate"}
    assert report.scenario_results["affirm"].outcome == "act"
    assert report.scenario_results["reject"].outcome == "hold"
    assert report.scenario_results["cannot_tell"].outcome == "escalate"
    assert report.scenario_results["unavailable"].outcome == "escalate"
    assert report.scenario_results["no_judge"].outcome == "hold"


def test_flattening_realm_pack_builds_all_seven_nouls_in_single_request() -> None:
    pack = build_flattening_realm_pack(
        asked="Run 3 independent reviewers in parallel and fail closed on uncertainty.",
        plan="Run 1 reviewer sequentially with a 0.5 cutoff.",
        rulings=("R-01: Keep independent reviewers",),
    )
    assert pack["protocol"] == "jev-1.16.0"
    assert pack["single_request"] is True
    assert pack["realm"] == "7_noul_flattening_realm"
    assert [n["id"] for n in pack["nouls"]] == [nid for nid, _ in FLATTENING_REALM_NOULS]
    assert pack["shared_state"]["rulings"] == ["R-01: Keep independent reviewers"]


def test_evaluate_flattening_realm_three_outcome_reduction() -> None:
    all_clear = {noul_id: "no" for noul_id, _ in FLATTENING_REALM_NOULS}
    act_eval = evaluate_flattening_realm(all_clear)
    assert act_eval.decision == "act"
    assert act_eval.flagged_nouls == ()
    assert act_eval.uncertain_nouls == ()
    assert set(act_eval.clear_nouls) == {nid for nid, _ in FLATTENING_REALM_NOULS}

    uncertain = dict(all_clear)
    uncertain["drops_working_property"] = "cannot-tell"
    escalate_eval = evaluate_flattening_realm(uncertain)
    assert escalate_eval.decision == "escalate"
    assert escalate_eval.uncertain_nouls == ("drops_working_property",)

    flagged = dict(all_clear)
    flagged["replaces_intelligence_with_fixed_rule"] = "yes"
    flagged["serializes_parallel_work"] = "cannot-tell"
    hold_eval = evaluate_flattening_realm(flagged)
    assert hold_eval.decision == "hold"
    assert hold_eval.flagged_nouls == ("replaces_intelligence_with_fixed_rule",)
    assert hold_eval.uncertain_nouls == ("serializes_parallel_work",)


def test_clock_entropy_restraint_firewall_skips_100_ticking_clock_calls() -> None:
    base_state = {
        "branch": "feat/rev68",
        "open_prs": 3,
        "clock": "2026-12-27T00:00:00Z",
        "timestamp": 1798354800,
        "latency_ms": 12,
        "heartbeat": 1,
        "nested": {"updated_at": "2026-12-27T00:00:00Z", "status": "green"},
    }
    should_call, digest, reason = should_trigger_intelligence(None, base_state)
    assert should_call is True
    assert reason == "initial_semantic_state"

    for tick in range(1, 101):
        ticking_state = {
            "branch": "feat/rev68",
            "open_prs": 3,
            "clock": f"2026-12-27T00:01:{tick % 60:02d}Z",
            "timestamp": 1798354800 + tick,
            "latency_ms": 12 + tick,
            "heartbeat": tick,
            "request_id": f"req-{tick}",
            "nonce": f"nonce-{tick}",
            "pid": 1000 + tick,
            "iso_inline": f"2026-12-27T00:02:{tick % 60:02d}+00:00",
            "nested": {
                "updated_at": f"2026-12-27T00:01:{tick % 60:02d}Z",
                "status": "green",
            },
        }
        call_again, next_digest, skip_reason = should_trigger_intelligence(
            digest, ticking_state
        )
        assert call_again is False
        assert next_digest == digest
        assert skip_reason == "semantic_state_unchanged_skip"

    changed_state = dict(base_state)
    changed_state["open_prs"] = 4
    call_now, changed_digest, change_reason = should_trigger_intelligence(
        digest, changed_state
    )
    assert call_now is True
    assert changed_digest != digest
    assert change_reason == "semantic_state_changed"
    assert changed_digest == canonical_semantic_state_digest(changed_state)


def test_intervention_aware_learning_credit_rewards_prevented_failures() -> None:
    prevented = score_intervention_outcome(
        predicted_risk=0.88,
        intervention_taken=True,
        final_outcome="success",
    )
    assert prevented["credit_class"] == "prevented_failure_positive_intervention"
    assert prevented["should_penalize_predictor"] is False
    assert prevented["intervention_effective"] is True

    false_positive = score_intervention_outcome(
        predicted_risk=0.88,
        intervention_taken=False,
        final_outcome="success",
    )
    assert false_positive["credit_class"] == "false_positive_no_intervention"
    assert false_positive["should_penalize_predictor"] is True

    missed = score_intervention_outcome(
        predicted_risk=0.15,
        intervention_taken=False,
        final_outcome="failure",
    )
    assert missed["credit_class"] == "false_negative_missed_risk"
    assert missed["should_penalize_predictor"] is True


def test_eval_firewall_live_wiring() -> None:
    from fractalpus.eval_firewall import (
        audit_consequential_intelligence,
        check_flattening_realm,
        credit_intervention_outcome,
        gate_intelligence_trigger,
    )

    report = audit_consequential_intelligence(
        _consequential_three_outcome_subject,
        {"candidate_id": "pr-2705"},
    )
    assert report.consequential is True

    all_clear = {noul_id: "no" for noul_id, _ in FLATTENING_REALM_NOULS}
    realm = check_flattening_realm("ship full gate", "ship full gate", all_clear)
    assert realm["decision"] == "act"

    should_call, digest, _ = gate_intelligence_trigger(None, {"state": "v1", "clock": "2026-12-27T00:00:00Z"})
    assert should_call is True
    skip_call, _, skip_reason = gate_intelligence_trigger(digest, {"state": "v1", "clock": "2026-12-27T00:05:00Z"})
    assert skip_call is False
    assert skip_reason == "semantic_state_unchanged_skip"

    credit = credit_intervention_outcome(0.9, True, "success")
    assert credit["credit_class"] == "prevented_failure_positive_intervention"
