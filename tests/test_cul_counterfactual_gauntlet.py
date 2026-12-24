"""Tests for fractalpus.cul.counterfactual_harness and regression integration (#1358, Epic #1093)."""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

from fractalpus.cul import counterfactual_harness as harness

EXPECTED_VARIANT_IDS = {
    "v01_baseline_healthy",
    "v02_clean_alternate_theme",
    "v03_hidden_primary_cta",
    "v04_hidden_ancestor_panel",
    "v05_zero_contrast_badge",
    "v06_clipped_overflow_card",
    "v07_disabled_primary_cta",
    "v08_missing_aria_input",
    "v09_duplicate_id_selector",
    "v10_unbalanced_script_dom",
}

EXPECTED_PASS_IDS = {"v01_baseline_healthy", "v02_clean_alternate_theme"}


def _deterministic_runner(
    *,
    variants: tuple[harness.CounterfactualVariant, ...] = harness.COUNTERFACTUAL_VARIANTS,
    parallel: bool = True,
    headless: bool = True,
) -> tuple[list[harness.VariantOutcome], float]:
    del parallel, headless
    started = time.perf_counter()
    outcomes: list[harness.VariantOutcome] = []
    for variant in variants:
        v_start = time.perf_counter()
        categories = harness.evaluate_variant_dom_defects(variant.html, [])
        predicted = "defect" if categories else "pass"
        outcomes.append(
            harness.VariantOutcome(
                id=variant.id,
                expected=variant.expected,
                predicted=predicted,
                passed=(predicted == variant.expected),
                duration_s=max(time.perf_counter() - v_start, 1e-6),
                focus_theft_events=None,
                error=None,
                defect_count=len(categories),
                categories=categories,
            )
        )
    return outcomes, max(time.perf_counter() - started, 1e-6)


def test_ten_required_variants_defined() -> None:
    assert len(harness.COUNTERFACTUAL_VARIANTS) == 10
    ids = {v.id for v in harness.COUNTERFACTUAL_VARIANTS}
    assert ids == EXPECTED_VARIANT_IDS
    expected_map = {v.id: v.expected for v in harness.COUNTERFACTUAL_VARIANTS}
    for pass_id in EXPECTED_PASS_IDS:
        assert expected_map[pass_id] == "pass"
    for defect_id in EXPECTED_VARIANT_IDS - EXPECTED_PASS_IDS:
        assert expected_map[defect_id] == "defect"


def test_run_counterfactual_harness_both_mode_deterministic_receipt() -> None:
    receipt = harness.run_counterfactual_harness(mode="both", runner=_deterministic_runner)
    assert receipt.ok is True
    assert receipt.aborted is False
    assert receipt.errors_count == 0
    assert receipt.false_positives == 0
    assert receipt.false_negatives == 0
    assert receipt.owned_pid_focus_theft_events is None
    assert receipt.sequential_duration_s is not None and receipt.sequential_duration_s > 0
    assert receipt.parallel_duration_s is not None and receipt.parallel_duration_s > 0
    assert receipt.sequential_vs_parallel_speedup >= 0.0
    assert len(receipt.variants) == 10

    by_id = {v["id"]: v for v in receipt.variants}
    for pass_id in EXPECTED_PASS_IDS:
        assert by_id[pass_id]["predicted"] == "pass"
        assert by_id[pass_id]["pass"] is True
        assert by_id[pass_id]["focus_theft_events"] is None
    for defect_id in EXPECTED_VARIANT_IDS - EXPECTED_PASS_IDS:
        assert by_id[defect_id]["predicted"] == "defect"
        assert by_id[defect_id]["pass"] is True
        assert by_id[defect_id]["defect_count"] >= 1


def test_run_counterfactual_harness_false_positive_and_negative_accounting() -> None:
    def inverted_runner(
        *,
        variants: tuple[harness.CounterfactualVariant, ...] = harness.COUNTERFACTUAL_VARIANTS,
        parallel: bool = True,
        headless: bool = True,
    ) -> tuple[list[harness.VariantOutcome], float]:
        del parallel, headless
        outcomes = [
            harness.VariantOutcome(
                id=v.id,
                expected=v.expected,
                predicted="defect" if v.expected == "pass" else "pass",
                passed=False,
                duration_s=0.001,
                focus_theft_events=0,
                error=None,
                defect_count=1 if v.expected == "pass" else 0,
                categories=["inverted_test"] if v.expected == "pass" else [],
            )
            for v in variants
        ]
        return outcomes, 0.01

    receipt = harness.run_counterfactual_harness(mode="parallel", runner=inverted_runner)
    assert receipt.ok is False
    assert receipt.false_positives == 2
    assert receipt.false_negatives == 8


def test_score_results_preserves_measured_focus_theft() -> None:
    def make_runner(theft_variant_id: str | None):
        def _run(*, variants, parallel: bool = True, headless: bool = True):
            del parallel, headless
            outcomes = [
                harness.VariantOutcome(
                    id=v.id,
                    expected=v.expected,
                    predicted=v.expected,
                    passed=True,
                    duration_s=0.001,
                    focus_theft_events=1 if v.id == theft_variant_id else 0,
                    error=None,
                    defect_count=0 if v.expected == "pass" else 1,
                    categories=[],
                )
                for v in variants
            ]
            return outcomes, 0.01

        return _run

    receipt_theft = harness.run_counterfactual_harness(
        mode="parallel", runner=make_runner("v01_baseline_healthy")
    )
    assert receipt_theft.owned_pid_focus_theft_events == 1

    receipt_clean = harness.run_counterfactual_harness(mode="parallel", runner=make_runner(None))
    assert receipt_clean.owned_pid_focus_theft_events == 0
    assert receipt_clean.ok is True


def test_load_external_rubric_validation(tmp_path: Path) -> None:
    valid_path = tmp_path / "valid_rubric.json"
    valid_path.write_text(
        json.dumps(
            {
                "variants": [
                    {"id": v.id, "expected": v.expected}
                    for v in harness.COUNTERFACTUAL_VARIANTS
                ]
            }
        ),
        encoding="utf-8",
    )
    loaded = harness.load_external_rubric(valid_path)
    assert loaded["rubric_loaded"] is True
    assert set(loaded["expected_by_id"].keys()) == EXPECTED_VARIANT_IDS

    bad_key_path = tmp_path / "bad_key_rubric.json"
    bad_key_path.write_text(
        json.dumps({"variants": [{"id": "v01_baseline_healthy", "expected_verdict": "pass"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="expected_verdict"):
        harness.load_external_rubric(bad_key_path)

    dup_path = tmp_path / "dup_rubric.json"
    dup_path.write_text(
        json.dumps(
            {
                "variants": [
                    {"id": "v01_baseline_healthy", "expected": "pass"},
                    {"id": "v01_baseline_healthy", "expected": "defect"},
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate"):
        harness.load_external_rubric(dup_path)


def test_live_regression_imports_counterfactual_harness_cleanly() -> None:
    reg_path = (
        Path(__file__).resolve().parents[1] / "scripts" / "cul_live_counterfactual_regression.py"
    )
    spec = importlib.util.spec_from_file_location("cul_live_counterfactual_regression", reg_path)
    assert spec is not None and spec.loader is not None
    reg = importlib.util.module_from_spec(spec)
    sys.modules["cul_live_counterfactual_regression"] = reg
    spec.loader.exec_module(reg)

    assert reg._load_gauntlet() is harness
    receipt = reg.run_regression(mode="parallel", use_browser=False)
    assert receipt.ok is True
    assert receipt.aborted is False
    assert receipt.gauntlet_receipt["verification_level"] == "fixture_only"
    assert receipt.verification_level == "unit_verified"
