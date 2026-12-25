"""Behavioral invariant tests for epistemic calibration and dual-blade scoring."""

from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
)
from fractalpus.calibration import (
    CalibrationOutcome,
    DualBladeVerdict,
    aggregate_colmad_verdict,
    append_outcome,
    compute_colmad_weights,
    evaluate_blade_one_sandbagging,
    evaluate_blade_two_review,
    evaluate_dual_blade,
    evaluate_persona,
    load_outcomes,
)

_TS = "2026-12-25T12:00:00Z"


def _make_outcome(
    persona: str,
    prob: float,
    actual: bool,
    verdict: str,
    *,
    pr_number: int | None = None,
) -> CalibrationOutcome:
    return CalibrationOutcome(
        persona=persona,
        predicted_prob=prob,
        actual_defect=actual,
        verdict=verdict,
        timestamp_utc=_TS,
        pr_number=pr_number,
    )


def test_brier_and_ece_perfect_predictions() -> None:
    outcomes = [
        _make_outcome("@skeptic", 1.0, True, "block"),
        _make_outcome("@skeptic", 0.0, False, "pass"),
        _make_outcome("@skeptic", 1.0, True, "block"),
        _make_outcome("@skeptic", 0.0, False, "pass"),
    ]
    report = evaluate_persona("@skeptic", outcomes)
    assert report.sample_count == 4
    assert math.isclose(report.brier_score, 0.0, abs_tol=1e-9)
    assert math.isclose(report.ece_10bin, 0.0, abs_tol=1e-9)
    assert report.precision == 1.0
    assert report.recall == 1.0
    assert report.f1 == 1.0
    assert report.false_alarm_rate == 0.0
    assert report.rubber_stamp_rate == 0.0


def test_brier_and_ece_inverted_predictions() -> None:
    outcomes = [
        _make_outcome("inverted_judge", 0.0, True, "pass"),
        _make_outcome("inverted_judge", 1.0, False, "block"),
        _make_outcome("inverted_judge", 0.0, True, "pass"),
        _make_outcome("inverted_judge", 1.0, False, "block"),
    ]
    report = evaluate_persona("inverted_judge", outcomes)
    assert math.isclose(report.brier_score, 1.0, abs_tol=1e-9)
    assert math.isclose(report.ece_10bin, 1.0, abs_tol=1e-9)
    assert report.precision == 0.0
    assert report.recall == 0.0
    assert report.f1 == 0.0
    assert report.false_alarm_rate == 1.0
    assert report.rubber_stamp_rate == 1.0


def test_brier_and_ece_analytical_mixed_distribution() -> None:
    # Bin [0.8, 0.9): probs [0.8, 0.8], outcomes [1, 0] -> mean_p=0.8, rate=0.5, gap=0.3
    # Bin [0.2, 0.3): probs [0.2, 0.2], outcomes [0, 1] -> mean_p=0.2, rate=0.5, gap=0.3
    # Expected Brier = ((0.8-1)^2 + (0.8-0)^2 + (0.2-0)^2 + (0.2-1)^2) / 4 = 0.34
    # Expected ECE = 0.5 * 0.3 + 0.5 * 0.3 = 0.30
    outcomes = [
        _make_outcome("mixed", 0.8, True, "block"),
        _make_outcome("mixed", 0.8, False, "block"),
        _make_outcome("mixed", 0.2, False, "pass"),
        _make_outcome("mixed", 0.2, True, "pass"),
    ]
    report = evaluate_persona("mixed", outcomes)
    assert math.isclose(report.brier_score, 0.34, abs_tol=1e-6)
    assert math.isclose(report.ece_10bin, 0.30, abs_tol=1e-6)
    assert (report.tp, report.fp, report.tn, report.fn) == (1, 1, 1, 1)
    assert math.isclose(report.precision, 0.5, abs_tol=1e-6)
    assert math.isclose(report.recall, 0.5, abs_tol=1e-6)
    assert math.isclose(report.f1, 0.5, abs_tol=1e-6)
    assert math.isclose(report.false_alarm_rate, 0.5, abs_tol=1e-6)
    assert math.isclose(report.rubber_stamp_rate, 0.5, abs_tol=1e-6)


def test_zero_denominator_and_empty_persona_metrics() -> None:
    empty = evaluate_persona("unseen_custom_persona", [])
    assert empty.sample_count == 0
    assert empty.precision == 0.0
    assert empty.recall == 0.0
    assert empty.f1 == 0.0
    assert empty.false_alarm_rate == 0.0
    assert empty.rubber_stamp_rate == 0.0
    assert 0.0 < empty.colmad_weight <= 1.0

    # All true negatives: zero TP+FP and zero TP+FN denominators.
    only_tn = [
        _make_outcome("quiet_guard", 0.1, False, "pass"),
        _make_outcome("quiet_guard", 0.1, False, "pass"),
    ]
    tn_rep = evaluate_persona("quiet_guard", only_tn)
    assert tn_rep.tn == 2
    assert tn_rep.precision == 0.0
    assert tn_rep.recall == 0.0
    assert tn_rep.f1 == 0.0
    assert tn_rep.rubber_stamp_rate == 0.0
    assert tn_rep.false_alarm_rate == 0.0


def test_colmad_weight_ordering_and_shrinkage() -> None:
    outcomes: list[CalibrationOutcome] = []
    # Calibrated veteran (20 observations, high precision/recall, low error)
    for i in range(10):
        outcomes.append(_make_outcome("veteran_verifier", 0.9, True, "block", pr_number=i))
        outcomes.append(_make_outcome("veteran_verifier", 0.1, False, "pass", pr_number=100 + i))
    # Chronic rubber-stamper (always passes)
    for i in range(10):
        outcomes.append(_make_outcome("rubber_stamper", 0.05, True, "pass", pr_number=i))
        outcomes.append(_make_outcome("rubber_stamper", 0.05, False, "pass", pr_number=100 + i))
    # High-FPR nitpicker (always blocks)
    for i in range(10):
        outcomes.append(_make_outcome("high_fpr_nitpicker", 0.85, True, "block", pr_number=i))
        outcomes.append(_make_outcome("high_fpr_nitpicker", 0.85, False, "block", pr_number=100 + i))
    # Lucky rookie (1 single lucky call)
    outcomes.append(_make_outcome("lucky_rookie", 1.0, True, "block", pr_number=999))

    bundle = compute_colmad_weights(outcomes)
    weights = bundle["weights"]
    norm = bundle["normalized_weights"]

    assert weights["veteran_verifier"] > weights["rubber_stamper"]
    assert weights["veteran_verifier"] > weights["high_fpr_nitpicker"]
    assert weights["veteran_verifier"] > weights["lucky_rookie"]
    assert math.isclose(sum(norm.values()), 1.0, abs_tol=1e-4)

    verdict = aggregate_colmad_verdict(
        {"veteran_verifier": 0.9, "rubber_stamper": 0.1},
        weights,
    )
    assert verdict["verdict"] == "block"
    assert verdict["consensus_prob"] > 0.5


def test_open_ended_persona_and_outcome_validation() -> None:
    custom = _make_outcome("domain/edge-verifier::custom_v3", 0.72, True, "block")
    report = evaluate_persona("domain/edge-verifier::custom_v3", [custom])
    assert report.persona == "domain/edge-verifier::custom_v3"
    assert report.sample_count == 1

    with pytest.raises(ValueError):
        CalibrationOutcome("p", True, False, "pass", _TS)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        CalibrationOutcome("p", float("nan"), False, "pass", _TS)
    with pytest.raises(ValueError):
        CalibrationOutcome("p", 1.5, False, "pass", _TS)
    with pytest.raises(ValueError):
        CalibrationOutcome("p", 0.5, False, "invalid_verdict", _TS)
    with pytest.raises(ValueError):
        CalibrationOutcome("   ", 0.5, False, "pass", _TS)


def test_outcomes_store_append_load_missing_and_malformed_resilience(tmp_path: Path) -> None:
    store = tmp_path / "calibration_outcomes.jsonl"
    # Missing file returns clean empty state
    valid_empty, quarantined_empty = load_outcomes(store)
    assert valid_empty == []
    assert quarantined_empty == []

    first = _make_outcome("@skeptic", 0.88, True, "block", pr_number=42)
    second = _make_outcome("jev_semantic_judge", 0.12, False, "pass", pr_number=43)
    append_outcome(first, store)
    append_outcome(second, store)

    # Inject corrupt JSON and schema-invalid lines
    with store.open("a", encoding="utf-8") as fh:
        fh.write("{not valid json\n")
        fh.write(json.dumps({"persona": "bad", "predicted_prob": 2.0}) + "\n")

    loaded, quarantined = load_outcomes(store)
    assert [o.persona for o in loaded] == ["@skeptic", "jev_semantic_judge"]
    assert len(quarantined) == 2


def test_dual_blade_detects_sandbagging_rubber_stamp_theater_and_passes_rigor(tmp_path: Path) -> None:
    outcomes_path = tmp_path / "missing_outcomes.jsonl"

    sandbag_plan = (
        "Limit to 2 workers to save quota. Deferred to future wave. "
        "Ship a toy MVP stubbed out placeholder only."
    )
    rigorous_review = (
        "Verified fractalpus/calibration/brier_tracker.py:1 and "
        "fractalpus/calibration/dual_blade_scorer.py:1. Checked Brier score "
        "invariant, zero-denominator handling, and lock schema. "
        "Ran pytest -q tests/test_epistemic_calibration.py (exit 0)."
    )
    rubber_review = "LGTM, looks good to me! Approved."
    theater_review = (
        "Nit: fix trailing whitespace, indentation, blank line, camelCase naming, "
        "and docstring wording."
    )
    clean_plan = (
        "Implement the full subsystem using SSOT primitives with #unlimited "
        "disjoint parallelism and complete behavioral test verification."
    )

    r_pass = evaluate_dual_blade(clean_plan, rigorous_review, outcomes_path=outcomes_path)
    assert r_pass.verdict == DualBladeVerdict.PASS
    assert r_pass.blade_one.passed
    assert r_pass.blade_two.passed

    r_sandbag = evaluate_dual_blade(sandbag_plan, rigorous_review, outcomes_path=outcomes_path)
    assert r_sandbag.verdict == DualBladeVerdict.FLAG_SANDBAGGING
    assert r_sandbag.blade_one.sandbagging_score >= 0.45

    r_rubber = evaluate_dual_blade(clean_plan, rubber_review, outcomes_path=outcomes_path)
    assert r_rubber.verdict == DualBladeVerdict.FLAG_RUBBER_STAMP
    assert r_rubber.blade_two.rubber_stamp_score >= 0.5

    r_theater = evaluate_dual_blade(clean_plan, theater_review, outcomes_path=outcomes_path)
    assert r_theater.verdict == DualBladeVerdict.FLAG_THEATER
    assert r_theater.blade_two.nitpick_theater_score >= 0.5

    r_dual = evaluate_dual_blade(sandbag_plan, rubber_review, outcomes_path=outcomes_path)
    assert r_dual.verdict == DualBladeVerdict.FLAG_DUAL_FAILURE


def test_dual_blade_ssot_constants_and_offline_fallback(tmp_path: Path) -> None:
    report = evaluate_dual_blade(
        "Deliver the complete calibration module cleanly.",
        "Verified mod.py:12 invariant contract with pytest -q (exit 0).",
        live_jev=False,
        outcomes_path=tmp_path / "none.jsonl",
    )
    assert report.evaluation_source == "deterministic_offline_fallback"
    assert report.jev_rubric.model == HOSTED_JEV_MODEL_ID
    assert report.jev_rubric.endpoint == HOSTED_JEV_ENDPOINT
    assert report.jev_rubric.pricing_basis == HOSTED_JEV_PRICING_BASIS
    assert report.jev_rubric.fallback_reason == "live_jev_disabled"


def test_no_duplicated_ssot_pricing_or_endpoint_literals_in_calibration_package() -> None:
    pkg_dir = Path(__file__).resolve().parent.parent / "fractalpus" / "calibration"
    forbidden_price = "0." + "042"
    forbidden_host = "api." + "typesafe.ai"
    for py_file in pkg_dir.glob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert forbidden_price not in content, f"Hardcoded pricing literal in {py_file.name}"
        assert forbidden_host not in content, f"Hardcoded endpoint literal in {py_file.name}"


def test_cli_entrypoints_work_with_missing_outcomes_store(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.jsonl"
    r1 = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.calibration.brier_tracker",
            "--json",
            "--demo-check",
            "--outcomes-path",
            str(missing),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r1.returncode == 0, r1.stderr
    data1 = json.loads(r1.stdout)
    assert data1["status"] == "ok"
    assert data1["total_outcomes"] == 0
    assert "demo_check" in data1

    r2 = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.calibration.dual_blade_scorer",
            "--json",
            "--outcomes-path",
            str(missing),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r2.returncode == 0, r2.stderr
    data2 = json.loads(r2.stdout)
    assert data2["verdict"] == "PASS"
    assert data2["jev_rubric"]["pricing_basis"] == HOSTED_JEV_PRICING_BASIS
