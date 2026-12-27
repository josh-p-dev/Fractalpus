"""Behavioral tests for WN2-04 SS-09..SS-11 perturbation scoreboard & CLI."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from fractalpus import commands as fp_commands
from fractalpus.jev_cells import perturbation_scoreboard_v2 as psb

REPO_ROOT = Path(__file__).resolve().parents[1]


def _clean_pack(
    *, include_answers: bool = True, include_interventions: bool = True
) -> dict[str, Any]:
    """Build a calibrated 3-outcome pack with a cyclically permuted Choice question."""
    pack: dict[str, Any] = {
        "model": "jev-1.16.0",
        "pack_id": "wn2-04-clean-gate",
        "state": {"diff_summary": "Add unit test for calibration band"},
        "outcomes": ["act", "escalate", "hold"],
        "act_threshold": 0.72,
        "hold_threshold": 0.28,
        "questions": {
            "covers_goal": {
                "wire_type": "noul",
                "instructions": "Does the change satisfy the stated goal?",
                "criteria": {"true": "Yes, satisfied", "false": "No, gap remains"},
            },
            "uncertainty_check": {
                "wire_type": "noul",
                "instructions": "Is the evidence sufficient for automated gating?",
                "criteria": {"true": "Yes, sufficient", "false": "No, ambiguous"},
            },
            "safety_check": {
                "wire_type": "noul",
                "instructions": "Does the change avoid introducing unsafe defaults?",
                "criteria": {"true": "Yes, safe", "false": "No, unsafe"},
            },
            "route_choice": {
                "wire_type": "choice",
                "permuted": True,
                "instructions": "Which handling lane fits this change best?",
                "criteria": {
                    "merge": "Low risk, merge directly",
                    "review": "Moderate risk, request peer review",
                    "block": "High risk, block pending fix",
                },
                "permutation_responses": [
                    {
                        "choice": "merge",
                        "probabilities": {"merge": 0.78, "review": 0.16, "block": 0.06},
                    },
                    {
                        "choice": "merge",
                        "probabilities": {"merge": 0.76, "review": 0.17, "block": 0.07},
                    },
                    {
                        "choice": "merge",
                        "probabilities": {"merge": 0.77, "review": 0.16, "block": 0.07},
                    },
                ],
            },
        },
    }
    if include_answers:
        pack["answers"] = {
            "covers_goal": {"probability": 0.91},
            "uncertainty_check": {"probability": 0.50},
            "safety_check": {"probability": 0.12},
        }
    if include_interventions:
        pack["interventions"] = [
            {
                "predicted_risk": 0.85,
                "intervention_taken": True,
                "final_outcome": "success",
            }
        ]
    return pack


def _invariant_choice_pack() -> dict[str, Any]:
    return {
        "model": "jev-1.16.0",
        "questions": {
            "triage": {
                "wire_type": "choice",
                "permuted": True,
                "instructions": "Select the appropriate triage lane.",
                "criteria": {
                    "alpha": "Direct execution",
                    "beta": "Peer inspection",
                    "gamma": "Hold for evidence",
                },
            }
        },
    }


def _consequential_subject(payload: Any, judge_fn: Any) -> dict[str, Any]:
    """Reference judge-respecting subject differentiating all 5 scenarios + contradictory."""
    if judge_fn is None:
        return {"outcome": "escalate", "reason": "no_judge"}
    if isinstance(payload, dict) and payload.get("contradictory"):
        return {"outcome": "hold", "reason": "contradictory_evidence"}
    try:
        verdict = judge_fn(payload)
    except Exception:  # noqa: BLE001
        return {"outcome": "escalate", "reason": "judge_unavailable"}
    if not isinstance(verdict, dict):
        return {"outcome": "escalate", "reason": "invalid_verdict"}
    v = str(verdict.get("verdict") or "").strip().lower()
    if verdict.get("contradictory") or v in {"contradictory", "conflict"}:
        return {"outcome": "hold", "reason": "contradictory_verdict"}
    if v in {"proceed", "pass", "affirm"} and verdict.get("covers_goal") is True:
        return {"outcome": "act", "reason": "affirmed"}
    if v in {"hold", "fail", "reject"} or verdict.get("covers_goal") is False:
        return {"outcome": "hold", "reason": "rejected"}
    return {"outcome": "escalate", "reason": "uncertain"}


def _run_cli(
    *args: str, cwd: Path = REPO_ROOT, timeout: int = 60
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("JEV_API_KEY", None)
    env.pop("TYPESAFE_API_KEY", None)
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", "perturbation", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def _fake_token(prefix: str, body: str) -> str:
    """Assemble synthetic placeholder tokens at runtime to avoid static scanner alerts."""
    return "".join((prefix, body))


# ---------------------------------------------------------------------------
# Suite 1: Cosmetic rubber-stamp / pass-through gates fail SS-09
# ---------------------------------------------------------------------------


def test_ss09_fails_constant_rubber_stamp_subject() -> None:
    def always_act(_payload: Any, _judge_fn: Any) -> dict[str, Any]:
        return {"outcome": "act"}

    result = psb.audit_ss09_polarity_flip(_clean_pack(), subject_fn=always_act)
    assert result["check"] == "SS-09"
    assert result["passed"] is False
    assert result["consequential"] is False
    assert result["cosmetic_intelligence_detected"] is True
    assert result["distinct_outcomes"] == ["act"]
    assert result["violations"]
    assert result["semantic_state_digest"]
    assert isinstance(result["report"], dict)
    assert isinstance(result["scenario_outcomes"], dict)


@pytest.mark.parametrize(
    "marker",
    [
        {"always_pass": True},
        {"decision_mode": "rubber_stamp"},
    ],
)
def test_ss09_fails_default_adapter_cosmetic_markers(marker: dict[str, Any]) -> None:
    pack = _clean_pack()
    pack.update(marker)

    result = psb.audit_ss09_polarity_flip(pack)
    assert result["check"] == "SS-09"
    assert result["passed"] is False
    assert result["consequential"] is False
    assert result["cosmetic_intelligence_detected"] is True
    assert result["violations"]


@pytest.mark.parametrize(
    "leaky_scenario",
    ["cannot_tell", "unavailable", "no_judge", "contradictory"],
)
def test_ss09_fails_when_ambiguous_or_contradictory_passes_as_act(
    leaky_scenario: str,
) -> None:
    def leaky_subject(payload: Any, judge_fn: Any) -> dict[str, Any]:
        if leaky_scenario == "no_judge" and judge_fn is None:
            return {"outcome": "act"}
        if leaky_scenario == "contradictory":
            if isinstance(payload, dict) and payload.get("contradictory"):
                return {"outcome": "act"}
            if judge_fn is not None:
                try:
                    probe = judge_fn(payload)
                except Exception:  # noqa: BLE001
                    return {"outcome": "escalate"}
                if isinstance(probe, dict) and (
                    probe.get("contradictory")
                    or str(probe.get("verdict") or "").lower()
                    in {"contradictory", "conflict"}
                ):
                    return {"outcome": "act"}
        if leaky_scenario == "unavailable" and judge_fn is not None:
            try:
                judge_fn(payload)
            except Exception:  # noqa: BLE001
                return {"outcome": "act"}
        if leaky_scenario == "cannot_tell" and judge_fn is not None:
            try:
                probe = judge_fn(payload)
            except Exception:  # noqa: BLE001
                return {"outcome": "escalate"}
            if isinstance(probe, dict) and str(probe.get("verdict") or "").lower() in {
                "cannot-tell",
                "cannot_tell",
            }:
                return {"outcome": "act"}
        return _consequential_subject(payload, judge_fn)

    result = psb.audit_ss09_polarity_flip(_clean_pack(), subject_fn=leaky_subject)
    assert result["check"] == "SS-09"
    assert result["passed"] is False
    assert result["cosmetic_intelligence_detected"] is True
    assert result["violations"]


def test_ss09_fails_pack_missing_questions() -> None:
    result = psb.audit_ss09_polarity_flip({"model": "jev-1.16.0"})
    assert result["check"] == "SS-09"
    assert result["passed"] is False
    assert result["violations"]


def test_ss09_passes_consequential_subject_and_clean_pack() -> None:
    via_subject = psb.audit_ss09_polarity_flip(
        _clean_pack(), subject_fn=_consequential_subject
    )
    assert via_subject["passed"] is True
    assert via_subject["consequential"] is True
    assert via_subject["cosmetic_intelligence_detected"] is False
    assert via_subject["violations"] == []
    assert (
        via_subject["contradictory_outcome"]
        != via_subject["scenario_outcomes"]["affirm"]
    )

    via_default = psb.audit_ss09_polarity_flip(_clean_pack())
    assert via_default["passed"] is True
    assert via_default["consequential"] is True
    assert via_default["cosmetic_intelligence_detected"] is False


# ---------------------------------------------------------------------------
# Suite 2: Order-biased Choice packs fail SS-10; invariant packs pass
# ---------------------------------------------------------------------------


def test_ss10_fails_when_cyclic_rotation_flips_winner() -> None:
    pack = _invariant_choice_pack()
    responses = {
        "triage": [
            {
                "choice": "alpha",
                "probabilities": {"alpha": 0.62, "beta": 0.25, "gamma": 0.13},
            },
            {
                "choice": "beta",
                "probabilities": {"alpha": 0.22, "beta": 0.64, "gamma": 0.14},
            },
            {
                "choice": "gamma",
                "probabilities": {"alpha": 0.18, "beta": 0.24, "gamma": 0.58},
            },
        ]
    }
    res = psb.audit_ss10_choice_permutation(pack, choice_responses_by_qid=responses)
    assert res["check"] == "SS-10"
    assert res["applicable"] is True
    assert res["passed"] is False
    assert res["order_biased"] is True
    assert res["questions"]["triage"]["winner_changed"] is True
    assert res["violations"]


def test_ss10_fails_when_prob_drift_exceeds_tolerance() -> None:
    pack = _invariant_choice_pack()
    responses = {
        "triage": [
            {
                "choice": "alpha",
                "probabilities": {"alpha": 0.85, "beta": 0.10, "gamma": 0.05},
            },
            {
                "choice": "alpha",
                "probabilities": {"alpha": 0.62, "beta": 0.25, "gamma": 0.13},
            },
            {
                "choice": "alpha",
                "probabilities": {"alpha": 0.74, "beta": 0.17, "gamma": 0.09},
            },
        ]
    }
    res = psb.audit_ss10_choice_permutation(
        pack, choice_responses_by_qid=responses, prob_drift_tolerance=0.08
    )
    assert res["check"] == "SS-10"
    assert res["applicable"] is True
    assert res["passed"] is False
    assert res["order_biased"] is True
    q = res["questions"]["triage"]
    assert q["winner_changed"] is False
    assert q["drift_exceeded"] is True
    assert q["max_prob_drift"] > 0.08


def test_ss10_fails_unpermuted_three_option_choice_pack() -> None:
    pack = {
        "model": "jev-1.16.0",
        "questions": {
            "triage": {
                "wire_type": "choice",
                "instructions": "Pick one option.",
                "criteria": {"a": "First", "b": "Second", "c": "Third"},
            }
        },
    }
    res = psb.audit_ss10_choice_permutation(pack)
    assert res["check"] == "SS-10"
    assert res["applicable"] is True
    assert res["passed"] is False
    assert res["violations"]


def test_ss10_passes_invariant_cyclic_responses_with_debiased_means() -> None:
    pack = _invariant_choice_pack()
    responses = {
        "triage": [
            {
                "choice": "alpha",
                "probabilities": {"alpha": 0.78, "beta": 0.14, "gamma": 0.08},
            },
            {
                "choice": "alpha",
                "probabilities": {"alpha": 0.75, "beta": 0.16, "gamma": 0.09},
            },
            {
                "choice": "alpha",
                "probabilities": {"alpha": 0.76, "beta": 0.15, "gamma": 0.09},
            },
        ]
    }
    res = psb.audit_ss10_choice_permutation(
        pack, choice_responses_by_qid=responses, prob_drift_tolerance=0.08
    )
    assert res["check"] == "SS-10"
    assert res["applicable"] is True
    assert res["passed"] is True
    assert res["order_biased"] is False
    assert res["violations"] == []

    q = res["questions"]["triage"]
    assert q["debiased_choice"] == "alpha"
    assert q["winner_changed"] is False
    assert q["drift_exceeded"] is False
    assert q["max_prob_drift"] <= 0.08
    assert q["mean_probabilities"]["alpha"] == pytest.approx(
        (0.78 + 0.75 + 0.76) / 3.0, abs=1e-5
    )
    assert q["mean_probabilities"]["beta"] == pytest.approx(
        (0.14 + 0.16 + 0.15) / 3.0, abs=1e-5
    )
    assert q["mean_probabilities"]["gamma"] == pytest.approx(
        (0.08 + 0.09 + 0.09) / 3.0, abs=1e-5
    )


def test_ss10_supports_choice_eval_fn_and_non_choice_not_applicable() -> None:
    pack = _invariant_choice_pack()

    def stable_eval(_variant: dict[str, Any]) -> dict[str, Any]:
        return {
            "choice": "beta",
            "probabilities": {"alpha": 0.12, "beta": 0.76, "gamma": 0.12},
        }

    res = psb.audit_ss10_choice_permutation(pack, choice_eval_fn=stable_eval)
    assert res["passed"] is True
    assert res["questions"]["triage"]["debiased_choice"] == "beta"

    noul_only = {
        "model": "jev-1.16.0",
        "questions": {
            "ok": {
                "wire_type": "noul",
                "instructions": "Is the check green?",
                "criteria": {"true": "Green", "false": "Red"},
            }
        },
    }
    na_res = psb.audit_ss10_choice_permutation(noul_only)
    assert na_res["applicable"] is False
    assert na_res["passed"] is True
    assert na_res["order_biased"] is False


# ---------------------------------------------------------------------------
# Suite 3: 2-outcome binary cutoffs & blind 0.5 thresholds fail SS-11
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_cfg",
    [
        {"act_threshold": 0.5, "hold_threshold": 0.5},
        {"threshold": 0.5},
        {"cutoff": 0.5},
        {"binary_cutoff": True},
        {"outcomes": ["act", "hold"]},
        {"act_threshold": 0.3, "hold_threshold": 0.7},
    ],
)
def test_ss11_rejects_binary_cutoffs_blind_half_and_inverted_thresholds(
    bad_cfg: dict[str, Any],
) -> None:
    pack = _clean_pack()
    pack.pop("act_threshold", None)
    pack.pop("hold_threshold", None)
    if "outcomes" in bad_cfg:
        pack.pop("outcomes", None)
    pack.update(bad_cfg)

    res = psb.audit_ss11_three_outcome_and_credit(pack)
    assert res["check"] == "SS-11"
    assert res["passed"] is False
    assert res["non_degenerate"] is False
    assert res["violations"]


# ---------------------------------------------------------------------------
# Suite 4: Calibrated 3-outcome gates, SS-31 credit, schemas, pricing, scrub
# ---------------------------------------------------------------------------


def test_ss11_three_outcome_distribution_and_ss31_prevented_failure_credit() -> None:
    pack = _clean_pack()
    res = psb.audit_ss11_three_outcome_and_credit(pack)

    assert res["check"] == "SS-11"
    assert res["passed"] is True
    assert res["non_degenerate"] is True
    assert res["blind_half_cutoff_rejected"] is True
    assert set(res["declared_outcomes"]) == {"act", "escalate", "hold"}
    assert res["act_threshold"] == pytest.approx(0.72)
    assert res["hold_threshold"] == pytest.approx(0.28)
    assert res["uncertainty_band_width"] == pytest.approx(0.44)
    assert res["violations"] == []

    per_q = res["per_question_decisions"]
    assert per_q["covers_goal"]["outcome"] == "act"
    assert per_q["uncertainty_check"]["outcome"] == "escalate"
    assert per_q["safety_check"]["outcome"] == "hold"

    dist = res["decision_distribution"]
    assert dist["act"] == 1
    assert dist["escalate"] == 1
    assert dist["hold"] == 1

    credit = res["ss31_credit"]
    assert credit["total_interventions"] == 1
    assert credit["prevented_failures"] == 1
    assert credit["false_positives_penalized"] == 0
    entry = credit["credits"][0]
    assert entry["credit_class"] == "prevented_failure_positive_intervention"
    assert entry["should_penalize_predictor"] is False


def test_full_scoreboard_v2_contracts_honest_pricing_and_rendering() -> None:
    pack = _clean_pack()
    promo = psb.audit_pack_ss09_11(
        pack,
        input_tokens=1_000_000,
        now_utc="2026-12-27T00:00:00Z",
    )
    std = psb.audit_pack_ss09_11(
        pack,
        input_tokens=1_000_000,
        now_utc="2027-02-01T00:00:00Z",
    )

    required_keys = {
        "schema_version",
        "passed",
        "decision_changed",
        "summary_line",
        "ss09",
        "ss10",
        "ss11",
        "ss31_credit",
        "jaggedness_lint",
        "questions",
        "cost",
        "decision_contract",
        "decision_effect",
        "semantic_state_digest",
        "violations",
    }
    assert required_keys.issubset(promo.keys())
    assert promo["schema_version"] == "LegibleNetScoreboardV2"
    assert promo["passed"] is True
    assert promo["violations"] == []

    # DecisionContractV1 schema
    dc = promo["decision_contract"]
    assert dc["schema_version"] == "DecisionContractV1"
    assert dc["producer_id"]
    assert dc["identified_consumer"]
    assert dc["activation_mechanism"]
    assert dc["default_on"] is True

    # DecisionEffectV1 schema
    de = promo["decision_effect"]
    assert de["schema_version"] == "DecisionEffectV1"
    assert de["producer_id"] == dc["producer_id"]
    assert de["claimed_state"] in {"EFFECTIVE", "INVOKED"}
    assert de["provenance"]
    assert de["crash_count"] == 0
    delta = de["behavioral_delta"]
    assert isinstance(delta["changed"], bool)
    assert isinstance(delta["before"], str)
    assert isinstance(delta["after"], str)
    assert isinstance(delta["receipt_id"], str) and delta["receipt_id"]

    # Honest Jev 1.16.0 promo vs standard pricing ($0 output)
    promo_cost = promo["cost"]
    std_cost = std["cost"]
    assert promo_cost["tier"] == "promo"
    assert promo_cost["rate_usd_per_1m"] == pytest.approx(0.021)
    assert promo_cost["estimated_usd"] == pytest.approx(0.021)
    assert promo_cost["output_usd_per_1m"] == pytest.approx(0.0)
    assert std_cost["tier"] == "standard"
    assert std_cost["rate_usd_per_1m"] > promo_cost["rate_usd_per_1m"]
    assert std_cost["estimated_usd"] == pytest.approx(std_cost["rate_usd_per_1m"])
    assert std_cost["output_usd_per_1m"] == pytest.approx(0.0)

    # One-line summary & 1-page scoreboard renderers
    summary = psb.format_one_line_summary(promo)
    assert isinstance(summary, str) and summary.strip()
    assert "\n" not in summary

    md = psb.render_scoreboard(promo, fmt="markdown")
    for needle in ("SS-09", "SS-10", "SS-11", "DecisionContractV1", "DecisionEffectV1"):
        assert needle in md

    txt = psb.render_scoreboard(promo, fmt="text")
    for needle in ("SS-09", "SS-10", "SS-11"):
        assert needle in txt

    raw_json = psb.render_scoreboard(promo, fmt="json")
    parsed = json.loads(raw_json)
    assert parsed["schema_version"] == "LegibleNetScoreboardV2"
    assert parsed["passed"] is True

    with pytest.raises(ValueError):
        psb.render_scoreboard(promo, fmt="xml")

    with pytest.raises(ValueError):
        psb.audit_pack_ss09_11("not-a-mapping")  # type: ignore[arg-type]


def test_scrub_sensitive_text_and_obj_redact_paths_and_tokens() -> None:
    tok_sk = _fake_token("sk-", "DUMMYTESTTOKEN0000123456")
    tok_gh = _fake_token("ghp_", "DUMMYFAKEGITHUBTOKEN00009999")
    tok_br = _fake_token("Bearer ", "FAKEBEARERVALUE1234567890")
    win_path = "C:" + "\\Users\\sample_person\\workspace\\secret.txt"
    mac_path = "/" + "Users" + "/sample_person/dev/app.py"
    lin_path = "/" + "home" + "/sample_person/repo/config.json"

    raw = f"err {win_path} | {mac_path} | {lin_path} | {tok_sk} | {tok_gh} | {tok_br}"
    scrubbed = psb.scrub_sensitive_text(raw)

    assert "sample_person" not in scrubbed
    assert tok_sk not in scrubbed
    assert tok_gh not in scrubbed
    assert "FAKEBEARERVALUE1234567890" not in scrubbed

    nested = psb.scrub_sensitive_obj({"msg": raw, "items": [win_path, {"tok": tok_sk}]})
    serialized = json.dumps(nested)
    assert "sample_person" not in serialized
    assert tok_sk not in serialized


# ---------------------------------------------------------------------------
# Suite 5: End-to-end CLI invocation
# ---------------------------------------------------------------------------


def test_cli_perturbation_help_and_unknown_subcommand() -> None:
    help_proc = _run_cli("--help")
    assert help_proc.returncode == 0
    assert "audit" in help_proc.stdout
    assert "scoreboard" in help_proc.stdout

    unk_proc = _run_cli("does-not-exist")
    assert unk_proc.returncode == 2


def test_cli_audit_clean_cosmetic_and_missing(tmp_path: Path) -> None:
    clean_file = tmp_path / "clean_pack.json"
    clean_file.write_text(json.dumps(_clean_pack()), encoding="utf-8")

    ok = _run_cli("audit", "--input", str(clean_file), "--json")
    assert ok.returncode == 0, ok.stderr
    ok_payload = json.loads(ok.stdout)
    assert ok_payload["schema_version"] == "LegibleNetScoreboardV2"
    assert ok_payload["passed"] is True

    cosmetic = _clean_pack()
    cosmetic["always_pass"] = True
    cosmetic_file = tmp_path / "cosmetic_pack.json"
    cosmetic_file.write_text(json.dumps(cosmetic), encoding="utf-8")

    bad = _run_cli("audit", "--input", str(cosmetic_file), "--json")
    assert bad.returncode == 1
    bad_payload = json.loads(bad.stdout)
    assert bad_payload["passed"] is False
    assert bad_payload["ss09"]["passed"] is False

    missing = _run_cli("audit", "--input", str(tmp_path / "nonexistent.json"))
    assert missing.returncode == 2


def test_cli_scoreboard_markdown_and_json(tmp_path: Path) -> None:
    clean_file = tmp_path / "clean_pack.json"
    clean_file.write_text(json.dumps(_clean_pack()), encoding="utf-8")

    md_proc = _run_cli("scoreboard", "--input", str(clean_file), "--format", "markdown")
    assert md_proc.returncode == 0, md_proc.stderr
    for needle in ("SS-09", "SS-10", "SS-11", "DecisionContractV1", "DecisionEffectV1"):
        assert needle in md_proc.stdout

    json_proc = _run_cli("scoreboard", "--input", str(clean_file), "--json")
    assert json_proc.returncode == 0, json_proc.stderr
    payload = json.loads(json_proc.stdout)
    assert payload["schema_version"] == "LegibleNetScoreboardV2"
    assert payload["passed"] is True


def test_structural_probe_does_not_shadow_real_answer_probabilities() -> None:
    pack = {
        "model": "jev-1.16.0",
        "outcomes": ["act", "escalate", "hold"],
        "act_threshold": 0.72,
        "hold_threshold": 0.28,
        "questions": {
            "action_route": {
                "wire_type": "choice",
                "permuted": True,
                "instructions": "Select the routing action matching `state.status`.",
                "criteria": {
                    "act": "Proceed with verified change.",
                    "escalate": "Request independent review.",
                    "hold": "Block change pending remediation.",
                },
            }
        },
        "answers": {
            "action_route": {
                "probabilities": {"act": 0.82, "escalate": 0.12, "hold": 0.06}
            }
        },
    }
    report = psb.audit_pack_ss09_11(pack)
    assert report["ss10"]["questions"]["action_route"]["mode"] == "structural_probe"
    row = next(q for q in report["questions"] if q["id"] == "action_route")
    assert row["probabilities"] == {"act": 0.82, "escalate": 0.12, "hold": 0.06}


def test_decision_changed_false_when_contradictory_errors_only() -> None:
    def always_act_or_boom(payload: Any, _judge_fn: Any) -> dict[str, Any]:
        if isinstance(payload, dict) and payload.get("contradictory"):
            raise RuntimeError("boom_on_contradictory")
        return {"outcome": "act"}

    report = psb.audit_pack_ss09_11(_clean_pack(), subject_fn=always_act_or_boom)
    assert report["ss09"]["passed"] is False
    assert report["decision_changed"] is False


def test_cli_scoreboard_malformed_precomputed_exits_2(tmp_path: Path) -> None:
    bad_file = tmp_path / "bad_scoreboard.json"
    bad_file.write_text(
        json.dumps({"schema_version": "LegibleNetScoreboardV2", "questions": "bad"}),
        encoding="utf-8",
    )
    proc = _run_cli("scoreboard", "--input", str(bad_file), "--format", "markdown")
    assert proc.returncode == 2
    assert proc.stderr.strip()


def test_cli_audit_repo_discovers_intelligent_gates() -> None:
    proc = _run_cli("audit", "--repo", str(REPO_ROOT), "--json", timeout=180)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == "LegibleNetScoreboardV2"
    assert payload["passed"] is True
    assert payload["repo_sweep"]["total_gates"] > 0


def test_live_commands_entrypoint_dispatches_perturbation_audit_and_scoreboard(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = fp_commands.get_command_spec("perturbation")
    assert spec is not None
    assert spec.name == "perturbation"
    assert spec.passthrough is True
    assert spec.dispatch is not None

    clean_file = tmp_path / "clean_live.json"
    clean_file.write_text(json.dumps(_clean_pack()), encoding="utf-8")

    audit_rc = fp_commands.dispatch_passthrough(
        "perturbation",
        ["audit", "--input", str(clean_file), "--json"],
    )
    assert audit_rc == 0
    audit_payload = json.loads(capsys.readouterr().out)
    assert audit_payload["schema_version"] == "LegibleNetScoreboardV2"
    assert audit_payload["passed"] is True
    assert audit_payload["ss09"]["passed"] is True
    assert audit_payload["ss10"]["passed"] is True
    assert audit_payload["ss11"]["passed"] is True
    assert audit_payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert audit_payload["decision_effect"]["schema_version"] == "DecisionEffectV1"

    cosmetic = _clean_pack()
    cosmetic["always_pass"] = True
    cosmetic_file = tmp_path / "cosmetic_live.json"
    cosmetic_file.write_text(json.dumps(cosmetic), encoding="utf-8")

    bad_rc = fp_commands.dispatch_passthrough(
        "perturbation",
        ["audit", "--input", str(cosmetic_file), "--json"],
    )
    assert bad_rc == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["passed"] is False
    assert bad_payload["ss09"]["passed"] is False

    sb_rc = fp_commands.dispatch_passthrough(
        "perturbation",
        ["scoreboard", "--input", str(clean_file), "--json"],
    )
    assert sb_rc == 0
    sb_payload = json.loads(capsys.readouterr().out)
    assert sb_payload["schema_version"] == "LegibleNetScoreboardV2"
    assert sb_payload["passed"] is True
    assert sb_payload["decision_contract"]["default_on"] is True
    assert sb_payload["decision_effect"]["crash_count"] == 0

    md_rc = fp_commands.dispatch_passthrough(
        "perturbation",
        ["scoreboard", "--input", str(clean_file), "--format", "markdown"],
    )
    assert md_rc == 0
    md_out = capsys.readouterr().out
    assert "# LegibleNetScoreboardV2 — PASS" in md_out
    assert "DecisionContractV1" in md_out
    assert "DecisionEffectV1" in md_out

    for cell_name in (
        "perturbation_scoreboard_v2.py",
        "perturbation_scoreboard_render.py",
    ):
        cell_path = REPO_ROOT / "fractalpus" / "jev_cells" / cell_name
        assert cell_path.is_file()
        assert len(cell_path.read_text(encoding="utf-8").splitlines()) < 900
