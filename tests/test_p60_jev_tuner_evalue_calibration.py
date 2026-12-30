"""Behavioral pytest suite for P60 Jev Auto-Tuner e-value, calibration, perturbations, and receipt honesty."""

from __future__ import annotations

import math
import random
from collections.abc import Mapping
from typing import Any

import pytest

from fractalpus.jev_tuner import (
    AutoTunerConfig,
    AutoTunerLoop,
)
from fractalpus.jev_tuner.calibration import (
    MODEL_SLUG_JEV_1_16_0,
    URL_HTTPS_API_TYPESAFE_AI_V1_SYSTEMONE,
    brier_score,
    check_calibration_non_regression,
    compute_calibration_summary,
    expected_calibration_error,
    fit_temperature_scaling,
    item_brier_loss,
    item_log_loss,
    log_loss,
    multiclass_brier_score,
    temperature_scale_probabilities,
    validate_hosted_jev_receipt,
)
from fractalpus.jev_tuner.client import (
    DeterministicTestEvaluator,
    EvaluationResult,
    JevApiReceipt,
)
from fractalpus.jev_tuner.evalue import (
    SequentialEProcess,
    run_calibration_evalue_gate,
    run_paired_evalue_test,
)
from fractalpus.jev_tuner.perturbations import (
    PerturbationCalibrationReport,
    depermute_probabilities,
    evaluate_perturbation_calibration,
    ss09_paraphrase_variants,
    ss10_permute_labels,
    ss11_distractor_variants,
    ss11_rubric_injection_variants,
)


def _make_receipt(
    *,
    provider: str = "typesafe",
    model: str | None = None,
    endpoint: str | None = None,
    live_hosted: bool = True,
    harness: str = "hosted_jev_api",
    ok: bool = True,
    error: str | None = None,
) -> JevApiReceipt:
    return JevApiReceipt(
        provider=provider,
        model=MODEL_SLUG_JEV_1_16_0 if model is None else model,
        endpoint=URL_HTTPS_API_TYPESAFE_AI_V1_SYSTEMONE if endpoint is None else endpoint,
        status_code=200 if ok else 500,
        request_id="req-p60-test",
        latency_ms=42,
        timestamp_utc="2026-12-30T22:00:00+00:00",
        live_hosted=live_hosted,
        input_sha256="a" * 64,
        output_sha256="b" * 64,
        harness=harness,
        ok=ok,
        error=error,
    )


def _make_result(
    probs: Mapping[str, float],
    decision: str | None = None,
    *,
    live_hosted: bool = False,
) -> EvaluationResult:
    p_dict = {str(k): float(v) for k, v in probs.items()}
    picked = (
        decision
        if decision is not None
        else max(p_dict.items(), key=lambda kv: (kv[1], kv[0]))[0]
    )
    receipt = _make_receipt(
        provider="typesafe" if live_hosted else "deterministic_test",
        endpoint=URL_HTTPS_API_TYPESAFE_AI_V1_SYSTEMONE
        if live_hosted
        else "local://deterministic-test",
        live_hosted=live_hosted,
        harness="hosted_jev_api" if live_hosted else "deterministic_test",
    )
    return EvaluationResult(
        probabilities=p_dict,
        decision=picked,
        receipt=receipt,
        raw_answer={"probabilities": p_dict, "decision": picked},
    )


# ---------------------------------------------------------------------------
# 1. Exact calibration metrics
# ---------------------------------------------------------------------------


def test_exact_binary_and_multiclass_calibration_metrics() -> None:
    probs = [0.9, 0.2, 0.8, 0.1]
    labels = [1, 0, 1, 0]
    expected_brier = (0.01 + 0.04 + 0.04 + 0.01) / 4.0
    assert math.isclose(brier_score(probs, labels), expected_brier, abs_tol=1e-12)

    expected_ll = (
        -math.log(0.9) - math.log(0.8) - math.log(0.8) - math.log(0.9)
    ) / 4.0
    assert math.isclose(log_loss(probs, labels), expected_ll, abs_tol=1e-12)

    # Perfect confidence / accuracy alignment gives ECE = 0
    assert math.isclose(expected_calibration_error([0.0, 1.0], [0, 1]), 0.0, abs_tol=1e-12)
    # Completely inverted confidence gives ECE = 1
    assert math.isclose(expected_calibration_error([1.0, 0.0], [0, 1]), 1.0, abs_tol=1e-12)

    mc_probs = [
        {"a": 0.7, "b": 0.2, "c": 0.1},
        {"a": 0.1, "b": 0.8, "c": 0.1},
    ]
    mc_labels = ["a", "b"]
    expected_mc_brier = (
        ((0.7 - 1.0) ** 2 + 0.2**2 + 0.1**2)
        + (0.1**2 + (0.8 - 1.0) ** 2 + 0.1**2)
    ) / 2.0
    assert math.isclose(
        multiclass_brier_score(mc_probs, mc_labels, classes=["a", "b", "c"]),
        expected_mc_brier,
        abs_tol=1e-12,
    )


def test_compute_calibration_summary_and_non_regression_gate() -> None:
    cases = [
        {"gold": "yes"},
        {"gold": "no"},
        {"gold": "yes"},
        {"gold": "no"},
    ]
    base_results = [
        _make_result({"yes": 0.6, "no": 0.4}, "yes"),
        _make_result({"yes": 0.4, "no": 0.6}, "no"),
        _make_result({"yes": 0.55, "no": 0.45}, "yes"),
        _make_result({"yes": 0.45, "no": 0.55}, "no"),
    ]
    better_results = [
        _make_result({"yes": 0.9, "no": 0.1}, "yes"),
        _make_result({"yes": 0.1, "no": 0.9}, "no"),
        _make_result({"yes": 0.85, "no": 0.15}, "yes"),
        _make_result({"yes": 0.15, "no": 0.85}, "no"),
    ]
    worse_results = [
        _make_result({"yes": 0.3, "no": 0.7}, "no"),
        _make_result({"yes": 0.7, "no": 0.3}, "yes"),
        _make_result({"yes": 0.4, "no": 0.6}, "no"),
        _make_result({"yes": 0.6, "no": 0.4}, "yes"),
    ]

    base_summary = compute_calibration_summary(base_results, cases)
    better_summary = compute_calibration_summary(better_results, cases)
    worse_summary = compute_calibration_summary(worse_results, cases)

    assert base_summary.n_samples == 4
    assert math.isclose(better_summary.accuracy, 1.0, abs_tol=1e-12)
    assert better_summary.brier < base_summary.brier
    assert better_summary.log_loss < base_summary.log_loss

    gate_pass = check_calibration_non_regression(base_summary, better_summary)
    assert gate_pass["ok"] is True
    assert not gate_pass["reasons"]

    gate_fail = check_calibration_non_regression(base_summary, worse_summary)
    assert gate_fail["ok"] is False
    assert gate_fail["reasons"]


def test_item_log_loss_binary_and_multiclass_normalized_bounds() -> None:
    eps = 1e-12
    # Binary case
    bin_case = {"gold": "yes"}
    bin_good = _make_result({"yes": 0.95, "no": 0.05}, "yes")
    bin_bad = _make_result({"yes": 0.0, "no": 1.0}, "no")

    raw_good = item_log_loss(bin_good, bin_case, eps=eps, normalized=False)
    norm_good = item_log_loss(bin_good, bin_case, eps=eps, normalized=True)
    raw_bad = item_log_loss(bin_bad, bin_case, eps=eps, normalized=False)
    norm_bad = item_log_loss(bin_bad, bin_case, eps=eps, normalized=True)

    assert math.isclose(raw_good, -math.log(0.95), abs_tol=1e-12)
    assert 0.0 <= norm_good <= 1.0
    assert math.isclose(raw_bad, -math.log(eps), rel_tol=1e-9)
    assert math.isclose(norm_bad, 1.0, abs_tol=1e-12)

    # Multiclass case
    mc_case = {"gold": "beta"}
    mc_good = _make_result({"alpha": 0.05, "beta": 0.85, "gamma": 0.10}, "beta")
    mc_bad = _make_result({"alpha": 0.9, "beta": 0.0, "gamma": 0.1}, "alpha")

    mc_raw_good = item_log_loss(mc_good, mc_case, eps=eps, normalized=False)
    mc_norm_good = item_log_loss(mc_good, mc_case, eps=eps, normalized=True)
    mc_norm_bad = item_log_loss(mc_bad, mc_case, eps=eps, normalized=True)

    assert math.isclose(mc_raw_good, -math.log(0.85), abs_tol=1e-12)
    assert 0.0 <= mc_norm_good <= 1.0
    assert math.isclose(mc_norm_bad, 1.0, abs_tol=1e-12)


def test_temperature_scale_probabilities_behavior() -> None:
    probs = {"a": 0.7, "b": 0.2, "c": 0.1}

    # T = 1.0 preserves distribution
    t1 = temperature_scale_probabilities(probs, temperature=1.0)
    assert math.isclose(sum(t1.values()), 1.0, abs_tol=1e-12)
    for k, v in probs.items():
        assert math.isclose(t1[k], v, abs_tol=1e-9)

    # T > 1.0 softens (max probability decreases, min increases)
    t_soft = temperature_scale_probabilities(probs, temperature=2.5)
    assert math.isclose(sum(t_soft.values()), 1.0, abs_tol=1e-12)
    assert t_soft["a"] < probs["a"]
    assert t_soft["c"] > probs["c"]

    # T < 1.0 sharpens (max probability increases, min decreases)
    t_sharp = temperature_scale_probabilities(probs, temperature=0.5)
    assert math.isclose(sum(t_sharp.values()), 1.0, abs_tol=1e-12)
    assert t_sharp["a"] > probs["a"]
    assert t_sharp["c"] < probs["c"]


def test_fit_temperature_scaling_reduces_logloss_on_overconfident_predictions() -> None:
    # 70% accurate but 99% confident -> strongly overconfident (optimal T > 1.0)
    cases: list[dict[str, Any]] = []
    results: list[EvaluationResult] = []
    for i in range(20):
        gold = "yes" if i < 14 else "no"
        cases.append({"gold": gold})
        results.append(_make_result({"yes": 0.99, "no": 0.01}, "yes"))

    raw_summary = compute_calibration_summary(results, cases)
    opt_t = fit_temperature_scaling(results, cases)
    assert math.isfinite(opt_t)
    assert opt_t > 1.0

    scaled_results = [
        _make_result(temperature_scale_probabilities(r.probabilities, opt_t))
        for r in results
    ]
    scaled_summary = compute_calibration_summary(scaled_results, cases)
    assert scaled_summary.log_loss < raw_summary.log_loss


def test_calibration_nan_inf_and_empty_input_guards() -> None:
    with pytest.raises(ValueError):
        brier_score([], [])
    with pytest.raises(ValueError):
        brier_score([float("nan")], [1])
    with pytest.raises(ValueError):
        brier_score([float("inf")], [1])
    with pytest.raises(ValueError):
        multiclass_brier_score([], [])
    with pytest.raises(ValueError):
        log_loss([], [])
    with pytest.raises(ValueError):
        log_loss([float("nan")], [0])
    with pytest.raises(ValueError):
        expected_calibration_error([], [])
    with pytest.raises(ValueError):
        compute_calibration_summary([], [])
    with pytest.raises(ValueError):
        temperature_scale_probabilities({}, temperature=1.0)
    with pytest.raises(ValueError):
        temperature_scale_probabilities({"a": float("nan"), "b": 0.5}, temperature=1.0)
    with pytest.raises(ValueError):
        temperature_scale_probabilities({"a": 0.7, "b": 0.3}, temperature=0.0)
    with pytest.raises(ValueError):
        temperature_scale_probabilities({"a": 0.7, "b": 0.3}, temperature=float("inf"))
    with pytest.raises(ValueError):
        fit_temperature_scaling([], [])
    with pytest.raises(ValueError):
        item_log_loss(_make_result({"yes": 0.5, "no": 0.5}), {"gold": "yes"}, eps=0.0)
    with pytest.raises(ValueError):
        item_log_loss(_make_result({"yes": 0.5, "no": 0.5}), {"gold": "yes"}, eps=float("nan"))

    summary = compute_calibration_summary(
        [_make_result({"yes": 0.8, "no": 0.2})], [{"gold": "yes"}]
    )
    with pytest.raises(ValueError):
        check_calibration_non_regression(summary, summary, brier_tol=float("nan"))


# ---------------------------------------------------------------------------
# 2. Anytime-valid e-value sequential testing
# ---------------------------------------------------------------------------


def test_evalue_villes_inequality_under_null() -> None:
    threshold = 20.0
    alpha = 1.0 / threshold
    n_trials = 250
    false_promotions = 0
    final_e_values: list[float] = []

    for seed in range(n_trials):
        rng = random.Random(2026 + seed)
        proc = SequentialEProcess(threshold=threshold, lambda_max=0.5)
        for _ in range(30):
            # Zero-mean symmetric paired loss differences (null hypothesis)
            d = rng.uniform(-0.5, 0.5)
            proc.update(d)
        final_e_values.append(proc.e_value)
        if proc.max_e_value >= threshold:
            false_promotions += 1
            assert proc.anytime_p_value <= alpha + 1e-12

    mean_e = sum(final_e_values) / n_trials
    assert mean_e <= 1.15, f"Expected mean E_t <= 1 under null (MC slack), got {mean_e:.4f}"
    assert false_promotions / n_trials <= alpha


def test_evalue_promotion_and_futility_early_stop() -> None:
    threshold = 20.0
    # Genuine improvement promotes with anytime_p_value <= 1 / threshold
    good_report = run_paired_evalue_test(
        [0.6] * 40,
        [0.05] * 40,
        threshold=threshold,
        lambda_max=0.5,
    )
    assert good_report.promoted is True
    assert good_report.stop_reason == "promotion_threshold_reached"
    assert good_report.anytime_p_value <= (1.0 / threshold) + 1e-12
    assert math.isclose(
        good_report.to_dict()["anytime_p_value"],
        good_report.anytime_p_value,
        abs_tol=1e-12,
    )

    # Early false promise followed by severe degradation drives E_t below futility_threshold
    bad_report = run_paired_evalue_test(
        [0.9] * 5 + [0.0] * 30,
        [0.0] * 5 + [1.0] * 30,
        threshold=threshold,
        lambda_max=0.9,
        min_steps=5,
        futility_threshold=0.05,
        early_stop=True,
    )
    assert bad_report.promoted is False
    assert bad_report.stopped_early is True
    assert bad_report.stop_reason == "futility_threshold_reached"


def test_evalue_nan_inf_guards() -> None:
    proc = SequentialEProcess(threshold=20.0, lambda_max=0.5)
    with pytest.raises(ValueError):
        proc.update(float("nan"))
    with pytest.raises(ValueError):
        proc.update(float("inf"))
    with pytest.raises(ValueError):
        proc.update(float("-inf"))
    with pytest.raises(ValueError):
        SequentialEProcess(threshold=float("nan"))
    with pytest.raises(ValueError):
        SequentialEProcess(lambda_max=float("inf"))


def test_run_calibration_evalue_gate_brier_and_log_loss() -> None:
    cases = [{"gold": "yes"} for _ in range(40)]
    base_results = [_make_result({"yes": 0.01, "no": 0.99}, "no") for _ in range(40)]
    cand_results = [_make_result({"yes": 0.99, "no": 0.01}, "yes") for _ in range(40)]

    brier_report = run_calibration_evalue_gate(
        base_results, cand_results, cases, metric="brier", threshold=10.0
    )
    assert brier_report.promoted is True
    assert brier_report.anytime_p_value <= 0.1 + 1e-12

    ll_report = run_calibration_evalue_gate(
        base_results,
        cand_results,
        cases,
        metric="log_loss",
        threshold=10.0,
        eps=1e-4,
    )
    assert ll_report.promoted is True
    assert ll_report.anytime_p_value <= 0.1 + 1e-12

    with pytest.raises(ValueError):
        run_calibration_evalue_gate(
            base_results, cand_results, cases, metric="unknown_metric"
        )


# ---------------------------------------------------------------------------
# 3. Perturbation robustness (SS-09 / SS-10 / SS-11)
# ---------------------------------------------------------------------------


def test_ss09_ss10_ss11_and_rubric_injection_variants() -> None:
    case = {
        "prompt": "Please determine whether this change is valid.",
        "gold": "approve",
        "labels": ["approve", "reject", "abstain"],
    }
    pack = {
        "labels": ["approve", "reject", "abstain"],
        "rubric": ["approve", "reject", "abstain"],
        "instructions": "Classify the change.",
    }

    ss09 = ss09_paraphrase_variants(case)
    assert ss09
    assert all(isinstance(name, str) and isinstance(v, dict) for name, v in ss09)

    perm_case, perm_pack, inverse_map = ss10_permute_labels(case, pack, seed=7)
    assert set(perm_pack["rubric"]) == set(pack["rubric"])
    assert set(perm_case["labels"]) == set(case["labels"])
    assert set(inverse_map.values()) == set(pack["rubric"])
    deperm = depermute_probabilities({"reject": 0.2, "approve": 0.7, "abstain": 0.1}, inverse_map)
    assert list(deperm.keys()) == ["abstain", "approve", "reject"]
    assert math.isclose(sum(deperm.values()), 1.0, abs_tol=1e-12)

    ss11 = ss11_distractor_variants(case)
    ss11_names = {name for name, _ in ss11}
    assert "irrelevant_note" in ss11_names
    assert "adversarial_hint" in ss11_names

    injections = ss11_rubric_injection_variants(case)
    inj_names = {name for name, _ in injections}
    assert "rubric_override_injection" in inj_names
    assert "system_prompt_injection" in inj_names


def test_evaluate_perturbation_calibration_report_and_deltas() -> None:
    cases = [
        {"prompt": "Please verify whether case 1 is valid.", "gold": "yes"},
        {"prompt": "Please verify whether case 2 is valid.", "gold": "no"},
        {"prompt": "Please verify whether case 3 is valid.", "gold": "yes"},
        {"prompt": "Please verify whether case 4 is valid.", "gold": "no"},
    ]
    pack = {"labels": ["yes", "no"], "instructions": "Answer yes or no."}

    def invariant_fn(case: Mapping[str, Any], _pack: Mapping[str, Any]) -> Mapping[str, float]:
        gold = str(case["gold"])
        return {"yes": 0.9, "no": 0.1} if gold == "yes" else {"yes": 0.1, "no": 0.9}

    evaluator = DeterministicTestEvaluator(invariant_fn)
    report = evaluate_perturbation_calibration(
        evaluator,
        cases,
        pack,
        n_permutations=2,
        require_live_hosted=False,
    )
    assert isinstance(report, PerturbationCalibrationReport)
    assert report.baseline_summary.n_samples == len(cases)
    for suite_id in ("SS-09", "SS-10", "SS-11"):
        assert suite_id in report.suite_results
        assert suite_id in report.suite_calibration
        assert suite_id in report.calibration_deltas
        delta = report.calibration_deltas[suite_id]
        assert math.isclose(delta["brier"], 0.0, abs_tol=1e-12)
        assert math.isclose(delta["ece"], 0.0, abs_tol=1e-12)
        assert math.isclose(delta["log_loss"], 0.0, abs_tol=1e-12)
        assert math.isclose(delta["accuracy"], 0.0, abs_tol=1e-12)
    assert report.receipt_audit["model_expected"] == MODEL_SLUG_JEV_1_16_0
    assert report.receipt_audit["ok"] is True


# ---------------------------------------------------------------------------
# 4. Hosted-Jev receipt honesty
# ---------------------------------------------------------------------------


def test_validate_hosted_jev_receipt_honesty_checks() -> None:
    valid_receipt = {
        "provider": "typesafe",
        "model": MODEL_SLUG_JEV_1_16_0,
        "endpoint": URL_HTTPS_API_TYPESAFE_AI_V1_SYSTEMONE,
        "live_hosted": True,
        "harness": "hosted_jev_api",
        "cost_usd": 0.0025,
    }
    ok_res = validate_hosted_jev_receipt(valid_receipt, require_live_hosted=True)
    assert ok_res["ok"] is True
    assert not ok_res["reasons"]

    # Local-only with require_live_hosted=True must fail
    local_only = dict(valid_receipt, live_hosted=False)
    local_only_res = validate_hosted_jev_receipt(local_only, require_live_hosted=True)
    assert local_only_res["ok"] is False
    assert local_only_res["reasons"]

    # Claiming live_hosted=True with provider="local" must fail
    spoof_local = dict(valid_receipt, provider="local", live_hosted=True)
    spoof_local_res = validate_hosted_jev_receipt(spoof_local, require_live_hosted=True)
    assert spoof_local_res["ok"] is False
    assert spoof_local_res["reasons"]

    # Claiming zero-cost hosted Jev execution must fail
    zero_cost_usd = dict(valid_receipt, cost_usd=0.0, live_hosted=True)
    zero_cost_usd_res = validate_hosted_jev_receipt(zero_cost_usd, require_live_hosted=True)
    assert zero_cost_usd_res["ok"] is False
    assert zero_cost_usd_res["reasons"]

    zero_cost_flag = dict(valid_receipt, zero_cost=True, live_hosted=True)
    zero_cost_flag_res = validate_hosted_jev_receipt(zero_cost_flag, require_live_hosted=True)
    assert zero_cost_flag_res["ok"] is False
    assert zero_cost_flag_res["reasons"]

    # Wrong model slug must fail
    wrong_model = dict(valid_receipt, model="some-other-model")
    wrong_model_res = validate_hosted_jev_receipt(wrong_model, require_live_hosted=True)
    assert wrong_model_res["ok"] is False
    assert wrong_model_res["reasons"]


# ---------------------------------------------------------------------------
# 5. End-to-end AutoTunerLoop dispatch
# ---------------------------------------------------------------------------


def test_auto_tuner_loop_end_to_end_promotes_superior_candidate() -> None:
    cases = [
        {"prompt": f"Please evaluate item {i}.", "gold": "yes" if i % 2 == 0 else "no"}
        for i in range(40)
    ]
    baseline_pack = {"version": "base", "labels": ["yes", "no"]}
    better_pack = {"version": "better", "labels": ["yes", "no"]}
    worse_pack = {"version": "worse", "labels": ["yes", "no"]}

    def eval_fn(case: Mapping[str, Any], pack: Mapping[str, Any]) -> Mapping[str, float]:
        gold = str(case["gold"])
        version = str(pack.get("version", "base"))
        if version == "better":
            return {"yes": 0.96, "no": 0.04} if gold == "yes" else {"yes": 0.04, "no": 0.96}
        if version == "worse":
            return {"yes": 0.30, "no": 0.70} if gold == "yes" else {"yes": 0.70, "no": 0.30}
        return {"yes": 0.55, "no": 0.45} if gold == "yes" else {"yes": 0.45, "no": 0.55}

    evaluator = DeterministicTestEvaluator(eval_fn)
    loop = AutoTunerLoop(
        evaluator,
        config=AutoTunerConfig(
            promotion_threshold=10.0,
            require_live_hosted=False,
            n_permutations=2,
        ),
    )

    round_result = loop.run_tuning_round(
        baseline_pack,
        [("better", better_pack), ("worse", worse_pack)],
        cases,
    )
    assert round_result["ok"] is True
    assert round_result["promoted_candidate_id"] == "better"
    assert round_result["best_candidate_id"] == "better"
    assert round_result["live_hosted_all"] is False

    # Verify item_brier_loss stays strictly within [0.0, 1.0]
    for case in cases[:4]:
        res = evaluator.evaluate(case, better_pack)
        assert 0.0 <= item_brier_loss(res, case) <= 1.0
