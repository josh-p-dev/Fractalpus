"""Tests for scripts/cul_counterfactual_gauntlet.py (#1358, Epic #1093)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "cul_counterfactual_gauntlet.py"
_SPEC = importlib.util.spec_from_file_location("cul_counterfactual_gauntlet", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
gauntlet = importlib.util.module_from_spec(_SPEC)
sys.modules["cul_counterfactual_gauntlet"] = gauntlet
_SPEC.loader.exec_module(gauntlet)


EXPECTED_VARIANT_IDS = {
    "healthy",
    "hidden_display_none",
    "disconnected_handler",
    "stale_data",
    "duplicate_control_name",
    "offline_as_empty",
}


def test_six_required_variants_defined() -> None:
    ids = {v.id for v in gauntlet.GAUNTLET_VARIANTS}
    assert ids == EXPECTED_VARIANT_IDS
    expected_map = {v.id: v.expected for v in gauntlet.GAUNTLET_VARIANTS}
    assert expected_map["healthy"] == "PASS"
    for bad_id in EXPECTED_VARIANT_IDS - {"healthy"}:
        assert expected_map[bad_id] == "FAIL"


def test_run_gauntlet_both_mode_deterministic_receipt() -> None:
    receipt = gauntlet.run_gauntlet(mode="both", use_browser=False)
    assert receipt.ok is True
    assert receipt.schema_version == gauntlet.SCHEMA_VERSION
    assert receipt.total_variants == 6
    assert receipt.correct_outcomes == 6
    assert receipt.false_positives == 0
    assert receipt.false_negatives == 0
    assert receipt.foreground_interference is None
    assert receipt.verification_level == "fixture_only"
    assert receipt.sequential_ms > 0
    assert receipt.parallel_ms > 0
    assert receipt.speedup_ratio >= 0.0
    assert len(receipt.variants) == 6
    by_id = {v["id"]: v for v in receipt.variants}
    assert by_id["healthy"]["predicted"] == "PASS"
    assert by_id["healthy"]["foreground_interference"] is None
    assert by_id["hidden_display_none"]["predicted"] == "FAIL"
    assert "hidden_display_none" in by_id["hidden_display_none"]["reason"]
    assert by_id["disconnected_handler"]["predicted"] == "FAIL"
    assert "disconnected_handler" in by_id["disconnected_handler"]["reason"]
    assert by_id["stale_data"]["predicted"] == "FAIL"
    assert "stale_data" in by_id["stale_data"]["reason"]
    assert by_id["duplicate_control_name"]["predicted"] == "FAIL"
    assert "duplicate_control_name" in by_id["duplicate_control_name"]["reason"]
    assert by_id["offline_as_empty"]["predicted"] == "FAIL"
    assert "offline_as_empty" in by_id["offline_as_empty"]["reason"]


def test_run_gauntlet_false_positive_and_negative_accounting() -> None:
    def inverted_evaluator(variant: gauntlet.GauntletVariant) -> gauntlet.VariantResult:
        predicted = "FAIL" if variant.expected == "PASS" else "PASS"
        return gauntlet.VariantResult(
            id=variant.id,
            expected=variant.expected,
            predicted=predicted,
            correct=False,
            reason="inverted_test",
            duration_ms=1.0,
            foreground_interference=0,
        )

    receipt = gauntlet.run_gauntlet(mode="parallel", evaluator=inverted_evaluator)
    assert receipt.ok is False
    assert receipt.correct_outcomes == 0
    assert receipt.false_positives == 1
    assert receipt.false_negatives == 5


def test_cli_self_test_json_and_output_file(tmp_path: Path) -> None:
    out_file = tmp_path / "gauntlet_receipt.json"
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "cul_counterfactual_gauntlet.py"
    proc = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--mode",
            "both",
            "--self-test",
            "--json",
            "--output",
            str(out_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["correct_outcomes"] == 6
    assert data["false_positives"] == 0
    assert data["false_negatives"] == 0
    assert data["foreground_interference"] is None
    assert data["verification_level"] == "fixture_only"
    assert out_file.exists()
    assert json.loads(out_file.read_text(encoding="utf-8")) == data


def test_score_results_preserves_measured_interference() -> None:
    def make_evaluator(interference_variant_id: str | None):
        def _eval(variant: gauntlet.GauntletVariant) -> gauntlet.VariantResult:
            measured = 1 if variant.id == interference_variant_id else 0
            return gauntlet.VariantResult(
                id=variant.id,
                expected=variant.expected,
                predicted=variant.expected,
                correct=True,
                reason="measured_test",
                duration_ms=1.0,
                foreground_interference=measured,
            )

        return _eval

    receipt_interfered = gauntlet.run_gauntlet(mode="parallel", evaluator=make_evaluator("healthy"))
    assert receipt_interfered.foreground_interference == 1
    assert receipt_interfered.ok is False

    receipt_clean = gauntlet.run_gauntlet(mode="parallel", evaluator=make_evaluator(None))
    assert receipt_clean.foreground_interference == 0
    assert receipt_clean.ok is True


def test_live_regression_reads_verification_level() -> None:
    reg_path = Path(__file__).resolve().parents[1] / "scripts" / "cul_live_counterfactual_regression.py"
    spec = importlib.util.spec_from_file_location("cul_live_counterfactual_regression", reg_path)
    assert spec is not None and spec.loader is not None
    reg = importlib.util.module_from_spec(spec)
    sys.modules["cul_live_counterfactual_regression"] = reg
    spec.loader.exec_module(reg)

    receipt = reg.run_regression(mode="parallel", use_browser=False)
    assert receipt.gauntlet_receipt["verification_level"] == "fixture_only"
    assert receipt.verification_level == "unit_verified"
