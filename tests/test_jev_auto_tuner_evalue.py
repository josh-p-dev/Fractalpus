"""Comprehensive behavioral & mathematical tests for fractalpus.jev_tuner."""

from __future__ import annotations

import json
import math
import os
import random
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from fractalpus.jev_tuner import (
    AutoTunerConfig,
    AutoTunerLoop,
    DeterministicTestEvaluator,
    HostedJevClient,
    SequentialEProcess,
    brier_score,
    check_calibration_non_regression,
    check_perturbation_gates,
    compute_calibration_summary,
    depermute_probabilities,
    expected_calibration_error,
    item_brier_loss,
    log_loss,
    run_paired_evalue_test,
    run_perturbation_audits,
    ss09_paraphrase_variants,
    ss10_permute_labels,
    ss11_distractor_variants,
)

WORKTREE_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. E-value martingale math
# ---------------------------------------------------------------------------


def test_evalue_identical_packs_stay_at_one_and_never_promote() -> None:
    losses = [0.1, 0.25, 0.0, 0.4, 0.15, 0.3, 0.05, 0.2] * 5
    report = run_paired_evalue_test(losses, losses, threshold=20.0)
    assert report.n_steps == len(losses)
    assert math.isclose(report.e_value, 1.0, rel_tol=0.0, abs_tol=1e-12)
    assert report.promoted is False
    assert report.stopped_early is False
    assert all(math.isclose(s.e_value, 1.0, abs_tol=1e-12) for s in report.history)


def test_evalue_null_zero_mean_false_promotion_rate_controlled() -> None:
    threshold = 20.0
    alpha = 1.0 / threshold  # 0.05
    trials = 200
    false_promotions = 0

    for seed in range(trials):
        rng = random.Random(10_000 + seed)
        proc = SequentialEProcess(threshold=threshold)
        for _ in range(40):
            d = rng.uniform(-0.4, 0.4)
            proc.update(d)
            if proc.e_value >= threshold:
                false_promotions += 1
                break

    rate = false_promotions / trials
    assert rate <= alpha, f"empirical false-promotion rate {rate:.4f} exceeded alpha={alpha:.4f}"


def test_evalue_superior_candidate_promotes_with_valid_step_history() -> None:
    base_losses = [0.45] * 40
    cand_losses = [0.05] * 40
    report = run_paired_evalue_test(base_losses, cand_losses, threshold=20.0)
    assert report.promoted is True
    assert report.e_value >= 20.0
    assert report.max_e_value >= report.e_value
    assert [s.index for s in report.history] == list(range(len(report.history)))
    assert all(s.factor > 0.0 for s in report.history)


def test_evalue_degraded_candidate_never_promotes() -> None:
    base_losses = [0.05] * 40
    cand_losses = [0.85] * 40
    report = run_paired_evalue_test(
        base_losses,
        cand_losses,
        threshold=20.0,
        futility_threshold=0.05,
        min_steps=5,
        early_stop=True,
    )
    assert report.promoted is False
    assert report.e_value <= 1.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"threshold": 0.0},
        {"threshold": -1.0},
        {"lambda_max": 0.0},
        {"lambda_max": 1.0},
    ],
)
def test_evalue_invalid_parameters_raise(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        SequentialEProcess(**kwargs)


# ---------------------------------------------------------------------------
# 2. Exact calibration & Brier scoring
# ---------------------------------------------------------------------------


def test_calibration_metrics_match_hand_computed_values() -> None:
    probs = [0.2, 0.8, 0.6, 0.1]
    labels = [0, 1, 0, 0]

    expected_brier = (0.04 + 0.04 + 0.36 + 0.01) / 4.0
    assert math.isclose(brier_score(probs, labels), expected_brier, abs_tol=1e-12)

    expected_ll = -sum(
        y * math.log(p) + (1 - y) * math.log(1 - p) for p, y in zip(probs, labels)
    ) / 4.0
    assert math.isclose(log_loss(probs, labels), expected_ll, abs_tol=1e-12)

    # With n_bins=2: bin [0, 0.5) -> (0.2,0), (0.1,0) |0-0.15|=0.15
    # bin [0.5, 1.0] -> (0.8,1), (0.6,0) |0.5-0.7|=0.20
    expected_ece = 0.5 * 0.15 + 0.5 * 0.20
    assert math.isclose(
        expected_calibration_error(probs, labels, n_bins=2), expected_ece, abs_tol=1e-12
    )


def test_calibration_non_regression_gate() -> None:
    cases = [
        {"id": "c0", "label": 0},
        {"id": "c1", "label": 1},
        {"id": "c2", "label": 0},
        {"id": "c3", "label": 1},
    ]
    base_eval = DeterministicTestEvaluator(
        lambda c, _p: {"yes": 0.8, "no": 0.2} if c["label"] == 1 else {"yes": 0.2, "no": 0.8}
    )
    worse_eval = DeterministicTestEvaluator(
        lambda c, _p: {"yes": 0.55, "no": 0.45} if c["label"] == 1 else {"yes": 0.45, "no": 0.55}
    )

    base_res = [base_eval.evaluate(c, {"id": "base"}) for c in cases]
    worse_res = [worse_eval.evaluate(c, {"id": "worse"}) for c in cases]

    base_sum = compute_calibration_summary(base_res, cases)
    worse_sum = compute_calibration_summary(worse_res, cases)

    assert math.isclose(item_brier_loss(base_res[0], cases[0]), 0.04, abs_tol=1e-12)
    gate_fail = check_calibration_non_regression(
        base_sum, worse_sum, brier_tol=0.0, ece_tol=1.0, log_loss_tol=1.0
    )
    assert gate_fail["ok"] is False

    gate_ok = check_calibration_non_regression(
        base_sum, base_sum, brier_tol=0.0, ece_tol=0.0, log_loss_tol=0.0
    )
    assert gate_ok["ok"] is True


# ---------------------------------------------------------------------------
# 3. SS-09, SS-10, SS-11 perturbation suites & canonical de-permutation
# ---------------------------------------------------------------------------


def test_ss09_ss10_ss11_variant_generators() -> None:
    case = {
        "id": "c1",
        "prompt": "Is the deployment healthy?",
        "label": 1,
        "labels": ["yes", "no"],
        "domain": "ops",
    }
    pack = {"id": "base", "labels": ["alpha", "beta", "gamma"]}

    ss09 = ss09_paraphrase_variants(case)
    assert len(ss09) >= 2
    assert all(
        (v[1] if isinstance(v, tuple) else v).get("id") == "c1" for v in ss09
    )

    p_case, p_pack, inv_map = ss10_permute_labels(case, pack, seed=1)
    assert isinstance(p_case, dict)
    assert isinstance(p_pack, dict)
    assert isinstance(inv_map, dict)
    mapped = depermute_probabilities({"alpha": 0.2, "beta": 0.3, "gamma": 0.5}, inv_map)
    assert math.isclose(sum(mapped.values()), 1.0, abs_tol=1e-12)

    ss11 = ss11_distractor_variants(case)
    assert len(ss11) >= 2
    assert all(
        (v[1] if isinstance(v, tuple) else v).get("prompt") != case["prompt"] for v in ss11
    )


def test_run_perturbation_audits_invariant_passes_and_gate_detects_regression() -> None:
    cases = [
        {"id": "p1", "prompt": "Is the build green?", "label": 1, "labels": ["yes", "no"]},
        {"id": "p2", "prompt": "Is the test flaky?", "label": 0, "labels": ["yes", "no"]},
    ]
    pack = {"id": "base"}

    inv_eval = DeterministicTestEvaluator(
        lambda c, _p: {"yes": 0.8, "no": 0.2} if c["label"] == 1 else {"yes": 0.2, "no": 0.8}
    )
    inv_audits = run_perturbation_audits(inv_eval, cases, pack)
    assert set(inv_audits.keys()) == {"SS-09", "SS-10", "SS-11"}
    for res in inv_audits.values():
        assert math.isclose(res.mean_abs_delta, 0.0, abs_tol=1e-12)
        assert math.isclose(res.flip_rate, 0.0, abs_tol=1e-12)

    def _fragile_scorer(c: Mapping[str, Any], _p: Mapping[str, Any]) -> dict[str, float]:
        if str(c["prompt"]) not in {"Is the build green?", "Is the test flaky?"}:
            return {"yes": 0.1, "no": 0.9} if c["label"] == 1 else {"yes": 0.9, "no": 0.1}
        return {"yes": 0.8, "no": 0.2} if c["label"] == 1 else {"yes": 0.2, "no": 0.8}

    fragile_eval = DeterministicTestEvaluator(_fragile_scorer)
    frag_audits = run_perturbation_audits(fragile_eval, cases, pack)
    gate = check_perturbation_gates(inv_audits, frag_audits, drift_tol=0.0, flip_tol=0.0)
    assert gate["ok"] is False


# ---------------------------------------------------------------------------
# 4. Closed-loop AutoTunerLoop gating
# ---------------------------------------------------------------------------


def _make_labeled_cases(n: int = 30) -> list[dict[str, Any]]:
    return [
        {
            "id": f"case_{i}",
            "prompt": f"Evaluate item {i}.",
            "label": 1 if i % 2 == 0 else 0,
            "labels": ["yes", "no"],
        }
        for i in range(n)
    ]


def test_autotuner_promotes_superior_calibrated_invariant_candidate() -> None:
    cases = _make_labeled_cases(60)

    def scorer(c: Mapping[str, Any], p: Mapping[str, Any]) -> dict[str, float]:
        y = c["label"]
        if p.get("id") == "good":
            return {"yes": 0.95, "no": 0.05} if y == 1 else {"yes": 0.05, "no": 0.95}
        return {"yes": 0.55, "no": 0.45} if y == 1 else {"yes": 0.45, "no": 0.55}

    cfg = AutoTunerConfig(promotion_threshold=20.0, require_live_hosted=False)
    loop = AutoTunerLoop(DeterministicTestEvaluator(scorer), cfg)
    decision = loop.evaluate_candidate(
        {"id": "base"}, {"id": "good"}, cases, candidate_id="good"
    )
    assert decision.promoted is True
    assert decision.candidate_id == "good"
    assert decision.live_hosted_all is False
    assert len(decision.receipts) > 0


def test_autotuner_rejects_degraded_candidate() -> None:
    cases = _make_labeled_cases(30)

    def scorer(c: Mapping[str, Any], p: Mapping[str, Any]) -> dict[str, float]:
        y = c["label"]
        if p.get("id") == "bad":
            return {"yes": 0.1, "no": 0.9} if y == 1 else {"yes": 0.9, "no": 0.1}
        return {"yes": 0.9, "no": 0.1} if y == 1 else {"yes": 0.1, "no": 0.9}

    cfg = AutoTunerConfig(promotion_threshold=20.0, require_live_hosted=False)
    loop = AutoTunerLoop(DeterministicTestEvaluator(scorer), cfg)
    decision = loop.evaluate_candidate(
        {"id": "base"}, {"id": "bad"}, cases, candidate_id="bad"
    )
    assert decision.promoted is False
    assert len(decision.reasons) >= 1


# ---------------------------------------------------------------------------
# 5. Hosted client fail-closed & receipt schema
# ---------------------------------------------------------------------------


def test_hosted_client_fails_closed_without_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("SYSTEMONE_API_KEY", raising=False)

    client = HostedJevClient()
    assert client.is_configured() is False

    from fractalpus.jev_tuner import HostedJevError

    with pytest.raises(HostedJevError) as exc_info:
        client.evaluate({"id": "x1", "prompt": "Hello?"}, {"id": "p1"})
    assert "missing" in str(exc_info.value).lower() or "api" in str(exc_info.value).lower()


def test_deterministic_test_evaluator_receipt_honesty() -> None:
    ev = DeterministicTestEvaluator(lambda _c, _p: {"yes": 0.75, "no": 0.25})
    res = ev.evaluate({"id": "n1", "prompt": "Ping?"}, {"id": "p1"})
    assert res.receipt.live_hosted is False
    assert math.isclose(res.probabilities["yes"], 0.75, abs_tol=1e-12)


# ---------------------------------------------------------------------------
# 6. Live CLI cell wiring & invocation
# ---------------------------------------------------------------------------


def _env_without_jev_keys() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("JEV_API_KEY", None)
    env.pop("SYSTEMONE_API_KEY", None)
    return env


def test_cli_jev_tune_help_and_status_json() -> None:
    env = _env_without_jev_keys()
    help_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "jev-tune", "--help"],
        cwd=WORKTREE_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    assert "status" in help_proc.stdout
    assert "audit" in help_proc.stdout
    assert "run" in help_proc.stdout

    status_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "jev-tune", "status", "--json"],
        cwd=WORKTREE_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert status_proc.returncode == 0, status_proc.stderr
    payload = json.loads(status_proc.stdout)
    assert payload["configured"] is False
    assert payload["model"] == "jev-1.16.0"
    assert "endpoint" in payload
    assert "live_hosted_capable" in payload


def test_cli_jev_tune_audit_and_run_fail_closed_without_keys(tmp_path: Path) -> None:
    env = _env_without_jev_keys()
    pack_path = tmp_path / "pack.json"
    cands_path = tmp_path / "cands.json"
    cases_path = tmp_path / "cases.json"

    pack_path.write_text(json.dumps({"id": "base"}), encoding="utf-8")
    cands_path.write_text(json.dumps([{"id": "cand1"}]), encoding="utf-8")
    cases_path.write_text(
        json.dumps([{"id": "c1", "prompt": "Is this ok?", "label": 1}]),
        encoding="utf-8",
    )

    audit_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "jev-tune",
            "audit",
            "--pack",
            str(pack_path),
            "--cases",
            str(cases_path),
            "--json",
        ],
        cwd=WORKTREE_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert audit_proc.returncode == 1
    audit_payload = json.loads(audit_proc.stdout)
    assert audit_payload["ok"] is False
    assert audit_payload["error"] == "missing_api_key"

    run_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "jev-tune",
            "run",
            "--baseline",
            str(pack_path),
            "--candidates",
            str(cands_path),
            "--cases",
            str(cases_path),
            "--json",
        ],
        cwd=WORKTREE_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run_proc.returncode == 1
    run_payload = json.loads(run_proc.stdout)
    assert run_payload["ok"] is False
    assert run_payload["error"] == "missing_api_key"
