"""Behavioral tests for #2098 (Jev rubric self-optimizer) and #2099 (negative-ledger antibodies)."""

from __future__ import annotations

import json
import math
from pathlib import Path
import time
from typing import Any

import pytest

from fractalpus.immune.negative_ledger_antibodies import (
    AntibodyEvaluationResult,
    NegativeLedgerAntibody,
    NegativeLedgerEntry,
    compile_antibodies,
    evaluate_pre_dispatch,
    evaluate_pre_pr,
    load_antibodies,
    mine_negative_ledger,
    save_antibodies,
    scrub_local_paths_and_secrets,
)
from fractalpus.jev_cells.rubric_self_optimizer import (
    JaggednessDiagnosis,
    ParetoArchive,
    ParetoEntry,
    RubricMetrics,
    RubricObservation,
    RubricPromotionVerdict,
    RubricSpec,
    brier_score_binary,
    brier_score_multiclass,
    compute_e_value_brier_diff,
    compute_f1_accuracy,
    diagnose_rubric,
    evaluate_promotion_gate,
    evaluate_rubric,
    expected_calibration_error,
    load_observations_jsonl,
    log_loss_binary,
    log_loss_multiclass,
    optimize_rubric,
    pearson_correlation,
    propose_non_jagged_variants,
    spearman_correlation,
)


def _assert_decision_contract_v1(contract: dict[str, Any]) -> None:
    assert isinstance(contract, dict)
    assert contract.get("schema_version") == "DecisionContractV1"
    assert isinstance(contract.get("producer_id"), str) and contract["producer_id"]
    assert isinstance(contract.get("identified_consumer"), str) and contract["identified_consumer"]
    assert isinstance(contract.get("activation_mechanism"), str) and contract["activation_mechanism"]
    assert isinstance(contract.get("default_on"), bool)


def _assert_decision_effect_v1(effect: dict[str, Any]) -> None:
    assert isinstance(effect, dict)
    assert effect.get("schema_version") == "DecisionEffectV1"
    assert isinstance(effect.get("producer_id"), str) and effect["producer_id"]
    assert effect.get("claimed_state") in {"EFFECTIVE", "INVOKED"}
    assert effect.get("provenance") == "live_execution"
    delta = effect.get("behavioral_delta")
    assert isinstance(delta, dict)
    assert isinstance(delta.get("changed"), bool)
    assert "before" in delta
    assert "after" in delta
    assert isinstance(delta.get("receipt_id"), str) and delta["receipt_id"]


# ---------------------------------------------------------------------------
# #2098: Exact Math & Calibration Primitives
# ---------------------------------------------------------------------------


def test_brier_score_binary_exact() -> None:
    # (0.8-1)^2=0.04, (0.2-0)^2=0.04, (0.6-1)^2=0.16, (0.9-0)^2=0.81 -> mean = 1.05/4 = 0.2625
    probs = [0.8, 0.2, 0.6, 0.9]
    outcomes = [1, 0, 1, 0]
    assert brier_score_binary(probs, outcomes) == pytest.approx(0.2625, abs=1e-12)
    assert brier_score_binary([1.0, 0.0], [1, 0]) == pytest.approx(0.0, abs=1e-12)
    assert brier_score_binary([0.0, 1.0], [1, 0]) == pytest.approx(1.0, abs=1e-12)


def test_brier_score_multiclass_exact() -> None:
    prob_dicts = [
        {"a": 0.7, "b": 0.2, "c": 0.1},  # true a: (0.7-1)^2+0.2^2+0.1^2 = 0.09+0.04+0.01 = 0.14
        {"a": 0.1, "b": 0.3, "c": 0.6},  # true c: 0.1^2+0.3^2+(0.6-1)^2 = 0.01+0.09+0.16 = 0.26
    ]
    outcomes = ["a", "c"]
    assert brier_score_multiclass(prob_dicts, outcomes) == pytest.approx(0.20, abs=1e-12)


def test_log_loss_binary_and_multiclass_exact_and_clipped() -> None:
    # Hand-calculated binary log-loss for [0.8, 0.2] vs [1, 0]
    expected_bin = -(math.log(0.8) + math.log(0.8)) / 2.0
    assert log_loss_binary([0.8, 0.2], [1, 0]) == pytest.approx(expected_bin, abs=1e-12)

    # Extreme 0.0 / 1.0 probabilities must be clipped without NaN/Inf
    extreme_bin = log_loss_binary([0.0, 1.0], [1, 0])
    assert math.isfinite(extreme_bin)
    assert extreme_bin > 20.0

    # Hand-calculated multiclass log-loss
    prob_dicts = [
        {"a": 0.8, "b": 0.2},
        {"a": 0.1, "b": 0.9},
    ]
    expected_multi = -(math.log(0.8) + math.log(0.9)) / 2.0
    assert log_loss_multiclass(prob_dicts, ["a", "b"]) == pytest.approx(expected_multi, abs=1e-12)

    extreme_multi = log_loss_multiclass([{"a": 0.0, "b": 1.0}], ["a"])
    assert math.isfinite(extreme_multi)
    assert extreme_multi > 20.0


def test_ece_f1_accuracy_and_correlations_exact() -> None:
    # Two bins with num_bins=2: [0.0, 0.5) has 2 items, [0.5, 1.0] has 2 items
    # Bin 0: conf=[0.2, 0.4] (mean 0.3), corr=[0, 0] (acc 0.0) -> |0.0-0.3|*0.5 = 0.15
    # Bin 1: conf=[0.8, 0.6] (mean 0.7), corr=[1, 1] (acc 1.0) -> |1.0-0.7|*0.5 = 0.15
    ece = expected_calibration_error([0.2, 0.4, 0.8, 0.6], [0, 0, 1, 1], num_bins=2)
    assert ece == pytest.approx(0.30, abs=1e-12)

    # probs=[0.9, 0.8, 0.3, 0.1], outcomes=[1, 0, 1, 0] at threshold=0.5 -> TP=1, FP=1, FN=1, TN=1
    f1, acc = compute_f1_accuracy([0.9, 0.8, 0.3, 0.1], [1, 0, 1, 0], threshold=0.5)
    assert f1 == pytest.approx(0.5, abs=1e-12)
    assert acc == pytest.approx(0.5, abs=1e-12)

    assert pearson_correlation([1.0, 2.0, 3.0], [2.0, 4.0, 6.0]) == pytest.approx(1.0, abs=1e-12)
    assert pearson_correlation([1.0, 2.0, 3.0], [6.0, 4.0, 2.0]) == pytest.approx(-1.0, abs=1e-12)
    assert pearson_correlation([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]) is None

    assert spearman_correlation([1.0, 2.0, 3.0], [10.0, 20.0, 30.0]) == pytest.approx(1.0, abs=1e-12)
    assert spearman_correlation([1.0, 2.0, 3.0], [30.0, 20.0, 10.0]) == pytest.approx(-1.0, abs=1e-12)
    assert spearman_correlation([5.0, 5.0, 5.0], [1.0, 2.0, 3.0]) is None


def test_compute_e_value_brier_diff_invariants() -> None:
    assert compute_e_value_brier_diff([], []) == pytest.approx(1.0)
    with pytest.raises(ValueError):
        compute_e_value_brier_diff([0.1, 0.2], [0.1])

    # Identical scores -> neutral e-value 1.0
    assert compute_e_value_brier_diff([0.2] * 10, [0.2] * 10) == pytest.approx(1.0, abs=1e-9)

    # Strongly better candidate -> e_value well above 20
    inc = [0.64] * 40
    cand = [0.04] * 40
    assert compute_e_value_brier_diff(inc, cand) >= 20.0

    # Worse candidate -> e_value < 1.0
    assert compute_e_value_brier_diff(cand, inc) < 1.0

    # Multiclass scale (2.0) should still produce valid finite positive e-value
    e_multi = compute_e_value_brier_diff([1.2] * 40, [0.1] * 40, is_multiclass=True)
    assert math.isfinite(e_multi) and e_multi >= 20.0


# ---------------------------------------------------------------------------
# #2098: Loading, Evaluation, Diagnosis, Variants, Promotion Gate, Pareto
# ---------------------------------------------------------------------------


def test_load_observations_jsonl_skips_malformed_and_joins_outcomes(tmp_path: Path) -> None:
    obs_file = tmp_path / "receipts.jsonl"
    out_file = tmp_path / "outcomes.jsonl"

    obs_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "obs_id": "o1",
                        "rubric_id": "risk_gate",
                        "rubric_version": "v1",
                        "wire_type": "noul",
                        "prediction": 0.85,
                        "latency_ms": 42.0,
                        "input_tokens": 120,
                        "split": "heldout",
                    }
                ),
                "{not-valid-json",
                json.dumps(["a", "list", "not", "object"]),
                json.dumps(
                    {
                        "call_id": "o2",
                        "rubric_id": "risk_gate",
                        "rubric_version": "v1",
                        "wire_type": "noul",
                        "prediction": 0.15,
                        "outcome": 0,
                        "latency_ms": 38.0,
                        "input_tokens": 110,
                        "split": "train",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    out_file.write_text(
        "\n".join(
            [
                json.dumps({"obs_id": "o1", "outcome": 1, "outcome_source": "ci"}),
                "corrupt line",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    obs, skipped = load_observations_jsonl(obs_file, outcomes_path=out_file)
    assert len(obs) == 2
    assert skipped >= 2
    by_id = {o.obs_id: o for o in obs}
    assert by_id["o1"].outcome == 1
    assert by_id["o1"].split == "heldout"
    assert by_id["o2"].outcome == 0
    assert by_id["o2"].split == "train"


def test_evaluate_rubric_supports_noul_score_and_choice() -> None:
    noul_spec = RubricSpec(
        rubric_id="r_noul",
        version="v1",
        wire_type="noul",
        instructions="Return true if the patch passes all unit tests.",
    )
    noul_obs = [
        RubricObservation("1", "r_noul", "v1", "noul", 0.9, 1, latency_ms=40.0, input_tokens=80),
        RubricObservation("2", "r_noul", "v1", "noul", 0.1, 0, latency_ms=50.0, input_tokens=100),
    ]
    m_noul = evaluate_rubric(noul_spec, noul_obs)
    assert isinstance(m_noul, RubricMetrics)
    assert m_noul.count == 2
    assert m_noul.brier_score == pytest.approx(0.01, abs=1e-12)
    assert m_noul.accuracy == pytest.approx(1.0, abs=1e-12)
    assert m_noul.p50_latency_ms == pytest.approx(45.0, abs=1e-9)
    assert m_noul.within_latency_target is True

    score_spec = RubricSpec(
        rubric_id="r_score",
        version="v1",
        wire_type="score",
        instructions="Score patch safety from 0.0 to 1.0.",
    )
    score_obs = [
        RubricObservation("1", "r_score", "v1", "score", 0.8, 1.0, latency_ms=30.0, input_tokens=90),
        RubricObservation("2", "r_score", "v1", "score", 0.2, 0.0, latency_ms=35.0, input_tokens=95),
    ]
    m_score = evaluate_rubric(score_spec, score_obs)
    assert m_score.brier_score == pytest.approx(0.04, abs=1e-12)

    choice_spec = RubricSpec(
        rubric_id="r_choice",
        version="v1",
        wire_type="choice",
        instructions="Select the dominant failure class.",
        options=("syntax", "runtime", "timeout"),
    )
    choice_obs = [
        RubricObservation(
            "1",
            "r_choice",
            "v1",
            "choice",
            {"syntax": 0.7, "runtime": 0.2, "timeout": 0.1},
            "syntax",
            latency_ms=60.0,
            input_tokens=120,
        ),
        RubricObservation(
            "2",
            "r_choice",
            "v1",
            "choice",
            {"syntax": 0.1, "runtime": 0.3, "timeout": 0.6},
            "timeout",
            latency_ms=70.0,
            input_tokens=130,
        ),
    ]
    m_choice = evaluate_rubric(choice_spec, choice_obs)
    assert m_choice.brier_score == pytest.approx(0.20, abs=1e-12)
    assert m_choice.accuracy == pytest.approx(1.0, abs=1e-12)


def test_diagnose_and_propose_non_jagged_variants_offline() -> None:
    jagged_spec = RubricSpec(
        rubric_id="jagged_gate",
        version="v1",
        wire_type="noul",
        instructions=(
            "Use your judgment: is the PR not invalid and does it also look good enough "
            "or seem fine overall?"
        ),
    )
    # Anti-correlated observations (predicts high when outcome=0, low when outcome=1)
    bad_obs = [
        RubricObservation(f"o{i}", "jagged_gate", "v1", "noul", 0.9 if i % 2 == 0 else 0.1, i % 2)
        for i in range(20)
    ]
    metrics = evaluate_rubric(jagged_spec, bad_obs)
    diagnosis = diagnose_rubric(jagged_spec, metrics)
    assert isinstance(diagnosis, JaggednessDiagnosis)
    assert diagnosis.is_anti_correlated is True
    assert diagnosis.is_miscalibrated is True
    assert diagnosis.is_jagged is True
    assert len(diagnosis.lint_findings) > 0
    assert len(diagnosis.reasons) > 0

    variants = propose_non_jagged_variants(jagged_spec, diagnosis=diagnosis)
    assert len(variants) >= 1
    assert all(isinstance(v, RubricSpec) for v in variants)
    assert all(v.instructions != jagged_spec.instructions for v in variants)

    # Optional llm_rewriter failure must degrade cleanly offline without raising
    def failing_rewriter(_spec: RubricSpec, _diag: JaggednessDiagnosis | None) -> str:
        raise RuntimeError("offline")

    safe_variants = propose_non_jagged_variants(
        jagged_spec,
        llm_rewriter=failing_rewriter,
        diagnosis=diagnosis,
    )
    assert len(safe_variants) >= 1


def test_promotion_gate_strict_heldout_and_e_value_invariants() -> None:
    inc = RubricSpec("gate", "v1", "noul", "Return true if CI passes.")
    cand = RubricSpec("gate", "v2", "noul", "Return true when exit code is 0.")

    def make_pair(
        split: str, n: int, inc_probs: tuple[float, float], cand_probs: tuple[float, float]
    ) -> tuple[list[RubricObservation], list[RubricObservation]]:
        inc_obs = [
            RubricObservation(
                f"{split}_{i}",
                "gate",
                "v1",
                "noul",
                inc_probs[0] if i % 2 == 0 else inc_probs[1],
                1 if i % 2 == 0 else 0,
                split=split,
            )
            for i in range(n)
        ]
        cand_obs = [
            RubricObservation(
                f"{split}_{i}",
                "gate",
                "v2",
                "noul",
                cand_probs[0] if i % 2 == 0 else cand_probs[1],
                1 if i % 2 == 0 else 0,
                split=split,
            )
            for i in range(n)
        ]
        return inc_obs, cand_obs

    # 1. Genuinely better on heldout with high e-value -> PROMOTED
    inc_good, cand_good = make_pair("heldout", 40, (0.2, 0.8), (0.9, 0.1))
    v_promote = evaluate_promotion_gate(inc, cand, inc_good, cand_good, e_value_threshold=20.0)
    assert isinstance(v_promote, RubricPromotionVerdict)
    assert v_promote.promoted is True
    assert v_promote.heldout_count == 40
    assert v_promote.heldout_brier_delta > 0.0
    assert v_promote.e_value >= 20.0
    _assert_decision_contract_v1(v_promote.decision_contract)
    _assert_decision_effect_v1(v_promote.decision_effect)

    # 2. Worse rubric -> NEVER promoted
    v_worse = evaluate_promotion_gate(inc, cand, cand_good, inc_good, e_value_threshold=20.0)
    assert v_worse.promoted is False
    assert v_worse.heldout_brier_delta < 0.0
    assert v_worse.e_value < 20.0

    # 3. Noisy / under-powered slight improvement -> NOT promoted
    inc_tiny, cand_tiny = make_pair("heldout", 4, (0.50, 0.50), (0.55, 0.45))
    v_tiny = evaluate_promotion_gate(inc, cand, inc_tiny, cand_tiny, e_value_threshold=20.0)
    assert v_tiny.promoted is False
    assert v_tiny.heldout_brier_delta > 0.0
    assert v_tiny.e_value < 20.0

    # 4. Train-only observations -> NEVER promoted (fail-closed!)
    inc_train, cand_train = make_pair("train", 40, (0.2, 0.8), (0.9, 0.1))
    v_train = evaluate_promotion_gate(inc, cand, inc_train, cand_train, e_value_threshold=20.0)
    assert v_train.promoted is False
    assert v_train.heldout_count == 0

    # 5. Reversed obs_id order still pairs correctly by obs_id
    v_rev = evaluate_promotion_gate(
        inc, cand, inc_good, list(reversed(cand_good)), e_value_threshold=20.0
    )
    assert v_rev.promoted is True
    assert v_rev.heldout_count == 40
    assert v_rev.heldout_brier_delta == pytest.approx(v_promote.heldout_brier_delta, abs=1e-12)
    assert v_rev.e_value == pytest.approx(v_promote.e_value, rel=1e-9)


def test_promotion_gate_multiclass_class_union_consistency() -> None:
    inc = RubricSpec("cls_gate", "v1", "choice", "Classify error.", options=("a", "b"))
    cand = RubricSpec("cls_gate", "v2", "choice", "Classify error type.", options=("a", "b"))

    # Include an outcome/key ("c") outside spec.options to verify union class set consistency
    inc_obs = [
        RubricObservation(
            f"m_{i}",
            "cls_gate",
            "v1",
            "choice",
            {"a": 0.9, "b": 0.1, "c": 0.0},
            "c",
            split="heldout",
        )
        for i in range(30)
    ]
    cand_obs = [
        RubricObservation(
            f"m_{i}",
            "cls_gate",
            "v2",
            "choice",
            {"a": 0.05, "b": 0.05, "c": 0.9},
            "c",
            split="heldout",
        )
        for i in range(30)
    ]
    verdict = evaluate_promotion_gate(inc, cand, inc_obs, cand_obs, e_value_threshold=20.0)
    expected_inc = brier_score_multiclass(
        [o.prediction for o in inc_obs], [o.outcome for o in inc_obs], classes=("a", "b", "c")
    )
    expected_cand = brier_score_multiclass(
        [o.prediction for o in cand_obs], [o.outcome for o in cand_obs], classes=("a", "b", "c")
    )
    assert verdict.incumbent_heldout_brier == pytest.approx(expected_inc, abs=1e-12)
    assert verdict.candidate_heldout_brier == pytest.approx(expected_cand, abs=1e-12)
    assert verdict.heldout_brier_delta == pytest.approx(expected_inc - expected_cand, abs=1e-12)
    assert verdict.promoted is True
    assert verdict.e_value >= 20.0
    _assert_decision_effect_v1(verdict.decision_effect)


def test_pareto_archive_dominance_and_round_trip(tmp_path: Path) -> None:
    archive = ParetoArchive()

    s1 = RubricSpec("r", "v1", "noul", "Prompt A")
    m1 = RubricMetrics("r", "v1", 20, 0.08, 0.25, 0.05, 0.90, 0.90, 0.8, 0.8, 0.25, 100.0, 50.0, True, [])
    d1 = diagnose_rubric(s1, m1)

    # Strictly dominated by s1 (worse brier, tokens, latency, and f1)
    s2 = RubricSpec("r", "v2", "noul", "Prompt B")
    m2 = RubricMetrics("r", "v2", 20, 0.20, 0.55, 0.20, 0.70, 0.70, 0.4, 0.4, 0.25, 250.0, 120.0, True, [])
    d2 = diagnose_rubric(s2, m2)

    # Non-dominated trade-off (slightly higher brier, much smaller tokens & latency)
    s3 = RubricSpec("r", "v3", "noul", "Prompt C")
    m3 = RubricMetrics("r", "v3", 20, 0.10, 0.30, 0.06, 0.88, 0.88, 0.75, 0.75, 0.25, 40.0, 20.0, True, [])
    d3 = diagnose_rubric(s3, m3)

    assert archive.add(s1, m1, d1) is True
    assert archive.add(s2, m2, d2) is False
    assert archive.add(s3, m3, d3) is True

    frontier = archive.frontier()
    assert all(isinstance(e, ParetoEntry) for e in frontier)
    assert {e.rubric_spec.version for e in frontier} == {"v1", "v3"}

    out_path = tmp_path / "pareto.json"
    archive.save_json(out_path)
    reloaded = ParetoArchive.load_json(out_path)
    assert {e.rubric_spec.version for e in reloaded.frontier()} == {"v1", "v3"}


def test_optimize_rubric_offline_runner() -> None:
    inc = RubricSpec(
        "opt_gate",
        "v1",
        "noul",
        "Use your judgment: is the patch not invalid and does it look good enough?",
    )
    obs = [
        RubricObservation(
            f"o{i}",
            "opt_gate",
            "v1",
            "noul",
            0.9 if i % 2 == 0 else 0.1,
            i % 2,
            split="heldout" if i >= 10 else "train",
        )
        for i in range(20)
    ]
    report = optimize_rubric(inc, obs)
    assert isinstance(report, dict)
    assert report["incumbent_diagnosis"]["is_jagged"] is True
    assert len(report["variants"]) >= 1
    assert report["promoted"] is False
    assert isinstance(report["archive_frontier"], list)
    assert len(report["archive_frontier"]) >= 1


# ---------------------------------------------------------------------------
# #2099: Negative-Ledger Antibody Compiler
# ---------------------------------------------------------------------------


def test_scrub_local_paths_and_secrets() -> None:
    win_path = "C:\\" + "Users\\" + "alice" + "\\secret\\proj\\app.py"
    mac_path = "/Us" + "ers/" + "bob" + "/work/key.txt"
    lin_path = "/ho" + "me/" + "carol" + "/.env"
    bearer_tok = "eyJhbGciOiJIUzI1NiJ9" + ".secret.sig"
    openai_tok = "sk-" + "1234567890abcdef" + "1234567890"
    gh_tok = "ghp_" + "abcdefghijklmnopqrstuvwxyz" + "123456"
    aws_tok = "AKIA" + "IOSFODNN7EXAMPLE"
    kv_secret = "super" + "secret123"
    tok_val = "tok_" + "abc987"
    pw_val = "pw_" + "xyz"
    quoted_kv_val = "quoted_" + "val_1"
    json_api_val = "json_" + "secretval"
    json_pw_val = "json_" + "pw12345"
    inline_env_val = "inline_" + "secret_999"

    raw = (
        f"Failed at {win_path} and {mac_path} and {lin_path} "
        f"with Bearer {bearer_tok} {openai_tok} {gh_tok} {aws_tok} "
        f"api_key={kv_secret} token={tok_val} password={pw_val} "
        f'api_key="{quoted_kv_val}" '
        f'{{"api_key": "{json_api_val}", "password": "{json_pw_val}"}} '
        f"export MY_SECRET_KEY={inline_env_val}"
    )
    cleaned = scrub_local_paths_and_secrets(raw)
    for leaked in (
        "alice",
        "bob",
        "carol",
        bearer_tok,
        openai_tok,
        gh_tok,
        aws_tok,
        kv_secret,
        tok_val,
        pw_val,
        quoted_kv_val,
        json_api_val,
        json_pw_val,
        inline_env_val,
    ):
        assert leaked not in cleaned


def test_mine_compile_dedup_and_escalate_auto_revert(tmp_path: Path) -> None:
    graveyard = tmp_path / "graveyard.jsonl"
    neg_ledger = tmp_path / "negative_ledger.jsonl"

    dev_path = "C:\\" + "Users\\" + "devuser" + "\\repo\\dispatch.py"
    graveyard.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "entry_id": "g1",
                        "receipt_id": "rcpt-g1",
                        "subsystem": "bus",
                        "files": ["fractalpus/bus/dispatch.py"],
                        "commands": ["pytest tests/test_bus.py"],
                        "error": "CircularImportError in dispatch.py",
                        "anti_pattern_tags": ["circular_import"],
                        "summary": f"Moved registry import to top-level in {dev_path}",
                        "safe_alternative": "Use lazy import inside dispatch function",
                        "status": "failed",
                    }
                ),
                "not valid json {{{",
                json.dumps(
                    {
                        "entry_id": "g_ok",
                        "subsystem": "bus",
                        "status": "passed",
                        "summary": "Clean successful run that should be ignored",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    neg_ledger.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "entry_id": "n1",
                        "receipt_id": "rcpt-n1",
                        "subsystem": "bus",
                        "files": ["fractalpus/bus/dispatch.py"],
                        "commands": ["pytest tests/test_bus.py"],
                        "error": "CircularImportError in dispatch.py",
                        "anti_pattern_tags": ["circular_import"],
                        "summary": "Top-level import reverted by watchdog",
                        "safe_alternative": "Keep lazy import inside handler",
                        "auto_revert": True,
                        "status": "AUTO_REVERT",
                    }
                ),
                json.dumps(["bad", "row"]),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    trajectories = [
        {
            "entry_id": "t1",
            "receipt_id": "rcpt-t1",
            "subsystem": "immune",
            "files": ["fractalpus/immune/gate.py"],
            "commands": ["ruff check fractalpus/immune/gate.py"],
            "error": "Unused import warnings",
            "anti_pattern_tags": ["dead_import"],
            "summary": "Warn-level lint regression",
            "safe_alternative": "Remove unused import before PR",
            "status": "failed",
            "severity": "warn",
        },
        {
            "entry_id": "t_clean",
            "subsystem": "docs",
            "status": "merged",
            "summary": "Clean PR merge must not produce an entry",
        },
    ]

    entries, skipped = mine_negative_ledger(
        graveyard_path=graveyard,
        negative_ledger_path=neg_ledger,
        trajectories=trajectories,
    )
    assert skipped >= 2
    assert all(isinstance(e, NegativeLedgerEntry) for e in entries)
    assert len(entries) == 3
    assert all("devuser" not in e.summary and "devuser" not in " ".join(e.error_patterns) for e in entries)

    antibodies = compile_antibodies(entries)
    assert all(isinstance(a, NegativeLedgerAntibody) for a in antibodies)
    # g1 and n1 share signature and MUST be deduplicated with auto_revert escalated to "block"
    bus_ab = [a for a in antibodies if a.subsystem == "bus"]
    assert len(bus_ab) == 1
    assert bus_ab[0].auto_revert_count == 1
    assert bus_ab[0].severity == "block"
    assert {"rcpt-g1", "rcpt-n1"}.issubset(set(bus_ab[0].source_receipt_ids))


def test_save_and_load_antibodies_json_and_jsonl_roundtrip(tmp_path: Path) -> None:
    entry = NegativeLedgerEntry(
        entry_id="e1",
        source="negative_ledger",
        signature_key="sig-git-force-push",
        file_patterns=("scripts/release.py",),
        command_patterns=("git push --force",),
        error_patterns=("non-fast-forward",),
        anti_pattern_tags=("force_push",),
        subsystem="git",
        summary="Force push overwrote main",
        safe_alternative="Use normal PR merge flow",
        is_auto_revert=True,
        severity="block",
        receipt_id="rcpt-fp-1",
        created_at="2026-12-27T00:00:00Z",
    )
    antibodies = compile_antibodies([entry])
    assert len(antibodies) == 1

    json_path = tmp_path / "antibodies.json"
    jsonl_path = tmp_path / "antibodies.jsonl"

    save_antibodies(antibodies, json_path)
    loaded_json, skipped_json = load_antibodies(json_path)
    assert skipped_json == 0
    assert len(loaded_json) == 1
    assert loaded_json[0].antibody_id == antibodies[0].antibody_id
    assert loaded_json[0].severity == "block"

    save_antibodies(antibodies, jsonl_path)
    # Append corrupt line to verify fail-closed skipping
    with jsonl_path.open("a", encoding="utf-8") as fh:
        fh.write("{corrupt-entry\n")
    loaded_jsonl, skipped_jsonl = load_antibodies(jsonl_path)
    assert skipped_jsonl == 1
    assert len(loaded_jsonl) == 1
    assert loaded_jsonl[0].antibody_id == antibodies[0].antibody_id


def test_counterfactual_prevention_and_fast_predicate_timing() -> None:
    block_ab = compile_antibodies(
        [
            NegativeLedgerEntry(
                entry_id="e_blk",
                source="negative_ledger",
                signature_key="sig-force-push",
                file_patterns=("scripts/release.py",),
                command_patterns=("git push --force",),
                error_patterns=("rejected",),
                anti_pattern_tags=("force_push",),
                subsystem="git",
                summary="Force push broke main history",
                safe_alternative="Open a PR instead of force pushing",
                is_auto_revert=True,
                severity="block",
                receipt_id="rcpt-101",
                created_at="2026-12-27T00:00:00Z",
            )
        ]
    )[0]
    warn_ab = compile_antibodies(
        [
            NegativeLedgerEntry(
                entry_id="e_wrn",
                source="graveyard",
                signature_key="sig-wide-glob",
                file_patterns=("docs/notes.md",),
                command_patterns=("python -m pytest",),
                error_patterns=("timeout",),
                anti_pattern_tags=("unscoped_test",),
                subsystem="docs",
                summary="Unscoped full test run timed out on docs-only change",
                safe_alternative="Target relevant doc tests only",
                is_auto_revert=False,
                severity="warn",
                receipt_id="rcpt-102",
                created_at="2026-12-27T00:00:00Z",
            )
        ]
    )[0]

    # 1. Matching block proposal -> BLOCK + prevented_dead_end=True
    res_block = evaluate_pre_dispatch(
        {
            "files": ["scripts/release.py"],
            "commands": ["git push --force origin main"],
            "subsystem": "git",
            "brief": "Force push release branch",
        },
        [block_ab, warn_ab],
    )
    assert isinstance(res_block, AntibodyEvaluationResult)
    assert res_block.action == "BLOCK"
    assert res_block.prevented_dead_end is True
    assert block_ab.antibody_id in res_block.matched_antibody_ids
    assert len(res_block.warnings) >= 1
    _assert_decision_contract_v1(res_block.decision_contract)
    _assert_decision_effect_v1(res_block.decision_effect)

    # 2. Matching warn proposal in pre-PR -> WARN + prevented_dead_end=True
    res_warn = evaluate_pre_pr(
        {
            "changed_files": ["docs/notes.md"],
            "commands": ["python -m pytest"],
            "subsystem": "docs",
            "title": "Update notes",
        },
        [block_ab, warn_ab],
    )
    assert res_warn.action == "WARN"
    assert res_warn.prevented_dead_end is True
    assert warn_ab.antibody_id in res_warn.matched_antibody_ids
    _assert_decision_contract_v1(res_warn.decision_contract)
    _assert_decision_effect_v1(res_warn.decision_effect)

    # 3. Unrelated clean proposal -> ALLOW + zero false positives
    res_allow = evaluate_pre_dispatch(
        {
            "files": ["README.md"],
            "commands": ["ruff check README.md"],
            "subsystem": "readme",
            "brief": "Fix typo in README",
        },
        [block_ab, warn_ab],
    )
    assert res_allow.action == "ALLOW"
    assert res_allow.prevented_dead_end is False
    assert res_allow.matched_antibody_ids == () or list(res_allow.matched_antibody_ids) == []

    # 3b. Same file with a different clean action -> ALLOW (no false positive)
    res_same_file = evaluate_pre_dispatch(
        {
            "files": ["scripts/release.py"],
            "commands": ["ruff check scripts/release.py"],
            "subsystem": "git",
            "brief": "Format release script docstrings",
        },
        [block_ab, warn_ab],
    )
    assert res_same_file.action == "ALLOW"
    assert res_same_file.prevented_dead_end is False

    # 3c. Exact filename boundary: app.py must NOT match src/my_app.py; release.py != release.py.bak
    app_ab = compile_antibodies(
        [
            NegativeLedgerEntry(
                entry_id="e_app",
                source="graveyard",
                signature_key="sig-app-boundary",
                file_patterns=("app.py",),
                command_patterns=(),
                error_patterns=(),
                anti_pattern_tags=(),
                subsystem="core",
                summary="Boundary check",
                safe_alternative="Use exact path",
                is_auto_revert=False,
                severity="warn",
                receipt_id="rcpt-app",
                created_at="2026-12-27T00:00:00Z",
            )
        ]
    )[0]
    assert app_ab.matches({"files": ["app.py"]}) is True
    assert app_ab.matches({"files": ["src/app.py"]}) is True
    assert app_ab.matches({"files": ["src/my_app.py"]}) is False
    assert block_ab.matches({"files": ["scripts/release.py.bak"], "commands": ["git push --force"]}) is False

    # 4. Fast predicate timing (<1ms per call averaged over 500 calls)
    pred = block_ab.fast_predicate
    sample_ctx = {"files": ["fractalpus/unrelated.py"], "commands": ["pytest tests/x.py"]}
    t0 = time.perf_counter()
    for _ in range(500):
        pred(sample_ctx)
    avg_ms = ((time.perf_counter() - t0) * 1000.0) / 500.0
    assert avg_ms < 1.0
