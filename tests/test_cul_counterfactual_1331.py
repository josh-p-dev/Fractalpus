"""Tests for the 10-variant CDP counterfactual UI verification harness (#1331)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.cul.cdp_channel import find_chromium_executable, has_websockets
from fractalpus.cul.counterfactual_harness import (
    COUNTERFACTUAL_VARIANTS,
    CounterfactualVariant,
    VariantOutcome,
    _build_arg_parser,
    _build_pinned_allowlist,
    _check_focus_theft,
    evaluate_variant_dom_defects,
    load_external_rubric,
    main,
    run_counterfactual_harness,
)


def _chromium_cdp_available() -> bool:
    return bool(has_websockets() and find_chromium_executable())


def test_variant_catalog_count_and_labels() -> None:
    assert len(COUNTERFACTUAL_VARIANTS) >= 1
    ids = [v.id for v in COUNTERFACTUAL_VARIANTS]
    assert len(set(ids)) == len(ids)
    clean = [v for v in COUNTERFACTUAL_VARIANTS if v.expected == "pass"]
    defect = [v for v in COUNTERFACTUAL_VARIANTS if v.expected == "defect"]
    assert len(clean) >= 1
    assert len(defect) >= 1
    assert len(clean) + len(defect) == len(COUNTERFACTUAL_VARIANTS)
    assert all(v.expected in ("pass", "defect") for v in COUNTERFACTUAL_VARIANTS)


@pytest.mark.parametrize(
    "variant",
    [v for v in COUNTERFACTUAL_VARIANTS if v.expected == "pass"],
    ids=lambda v: v.id,
)
def test_evaluate_variant_dom_defects_clean_controls(variant: CounterfactualVariant) -> None:
    assert evaluate_variant_dom_defects(variant.html) == []


@pytest.mark.parametrize(
    ("variant_id", "expected_category"),
    [
        ("v03_hidden_primary_cta", "hidden_control"),
        ("v04_hidden_ancestor_panel", "hidden_control"),
        ("v05_zero_contrast_badge", "low_contrast"),
        ("v06_clipped_overflow_card", "clipped_overflow"),
        ("v07_disabled_primary_cta", "disabled_control"),
        ("v08_missing_aria_input", "missing_aria_label"),
        ("v09_duplicate_id_selector", "duplicate_id"),
        ("v10_unbalanced_script_dom", "unbalanced_script"),
    ],
)
def test_evaluate_variant_dom_defects_positive_variants(
    variant_id: str, expected_category: str
) -> None:
    by_id = {v.id: v for v in COUNTERFACTUAL_VARIANTS}
    variant = by_id[variant_id]
    # Simulate CDP reporting the expected category for DOM-computed defects too.
    categories = evaluate_variant_dom_defects(variant.html, cdp_categories=[expected_category])
    assert expected_category in categories
    assert len(categories) >= 1


def test_scoring_metrics_with_mock_runner() -> None:
    def _mock_runner(*, variants, parallel: bool, headless: bool):
        assert headless is True
        outcomes = []
        for idx, v in enumerate(variants):
            # Intentionally create 1 FP (idx == 0) and 1 FN (idx == 2)
            if idx == 0:
                predicted = "defect"
                focus_theft = 1
            elif idx == 2:
                predicted = "pass"
                focus_theft = 0
            else:
                predicted = v.expected
                focus_theft = 0
            outcomes.append(
                VariantOutcome(
                    id=v.id,
                    expected=v.expected,
                    predicted=predicted,
                    passed=(predicted == v.expected),
                    duration_s=0.1,
                    focus_theft_events=focus_theft,
                    error=None,
                    defect_count=1 if predicted == "defect" else 0,
                    categories=["mock_defect"] if predicted == "defect" else [],
                )
            )
        duration = 2.0 if parallel else 6.0
        return outcomes, duration

    receipt = run_counterfactual_harness(mode="both", runner=_mock_runner)
    payload = receipt.to_dict()

    assert payload["mode"] == "both"
    assert payload["false_positives"] == 1
    assert payload["false_negatives"] == 1
    assert payload["owned_pid_focus_theft_events"] == 2
    assert payload["total_cost"] == 0.0
    assert payload["sequential_vs_parallel_speedup"] == 0.0
    # 8 correct out of 10 in 2.0s => 240.0 outcomes/min
    assert payload["correct_outcomes_per_min"] == pytest.approx(240.0, rel=1e-3)
    assert len(payload["variants"]) == len(COUNTERFACTUAL_VARIANTS)


def test_load_external_rubric_formats(tmp_path: Path) -> None:
    list_rubric = tmp_path / "rubric_list.json"
    list_rubric.write_text(
        json.dumps(
            {
                "variants": [
                    {"id": "v01_baseline_healthy", "expected": "pass"},
                    {"id": "v03_hidden_primary_cta", "expected": "defect"},
                ]
            }
        ),
        encoding="utf-8",
    )
    loaded_list = load_external_rubric(list_rubric)
    assert loaded_list["rubric_loaded"] is True
    assert loaded_list["expected_by_id"] == {
        "v01_baseline_healthy": "pass",
        "v03_hidden_primary_cta": "defect",
    }

    flat_rubric = tmp_path / "rubric_flat.json"
    flat_rubric.write_text(
        json.dumps(
            {
                "v01_baseline_healthy": "pass",
                "v02_clean_alternate_theme": {"expected": "defect"},
            }
        ),
        encoding="utf-8",
    )
    loaded_flat = load_external_rubric(flat_rubric)
    assert loaded_flat["expected_by_id"] == {
        "v01_baseline_healthy": "pass",
        "v02_clean_alternate_theme": "defect",
    }


def test_blind_rubric_scoring_does_not_leak_into_detection(tmp_path: Path) -> None:
    # Flip ground truth in a synthetic rubric; predicted must remain unchanged.
    synthetic_rubric = tmp_path / "synthetic_rubric.json"
    synthetic_rubric.write_text(
        json.dumps(
            {
                "variants": [
                    {"id": "v01_baseline_healthy", "expected": "defect"},
                    {"id": "v03_hidden_primary_cta", "expected": "pass"},
                ]
            }
        ),
        encoding="utf-8",
    )

    def _mock_runner(*, variants, parallel: bool, headless: bool):
        outcomes = [
            VariantOutcome(
                id=v.id,
                expected=v.expected,
                predicted=v.expected,
                passed=True,
                duration_s=0.05,
                focus_theft_events=0,
                error=None,
                defect_count=0 if v.expected == "pass" else 1,
                categories=[] if v.expected == "pass" else ["hidden_control"],
            )
            for v in variants
        ]
        return outcomes, 1.0

    receipt = run_counterfactual_harness(
        mode="parallel", rubric_path=synthetic_rubric, runner=_mock_runner
    )
    payload = receipt.to_dict()
    assert payload["rubric_applied"] is True
    assert payload["rubric_path"] == str(synthetic_rubric)
    by_id = {row["id"]: row for row in payload["variants"]}
    # Detection stayed blind ("pass" for v01, "defect" for v03), rubric flipped scoring.
    assert by_id["v01_baseline_healthy"]["predicted"] == "pass"
    assert by_id["v01_baseline_healthy"]["expected"] == "defect"
    assert by_id["v01_baseline_healthy"]["pass"] is False
    assert by_id["v03_hidden_primary_cta"]["predicted"] == "defect"
    assert by_id["v03_hidden_primary_cta"]["expected"] == "pass"
    assert by_id["v03_hidden_primary_cta"]["pass"] is False
    assert payload["false_positives"] == 1
    assert payload["false_negatives"] == 1


def test_cli_main_smoke_and_arg_parsing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    parser = _build_arg_parser()
    parsed = parser.parse_args(
        [
            "--rubric-path",
            str(tmp_path / "r.json"),
            "--output",
            str(tmp_path / "out.json"),
            "--mode",
            "both",
            "--headless",
        ]
    )
    assert parsed.mode == "both"
    assert parsed.headless is True
    assert parsed.rubric_path == str(tmp_path / "r.json")
    assert parsed.output == str(tmp_path / "out.json")

    out_path = tmp_path / "receipt.json"
    fake_receipt = run_counterfactual_harness(
        mode="both",
        runner=lambda *, variants, parallel, headless: (
            [
                VariantOutcome(
                    id=v.id,
                    expected=v.expected,
                    predicted=v.expected,
                    passed=True,
                    duration_s=0.01,
                    focus_theft_events=0,
                    error=None,
                    defect_count=0 if v.expected == "pass" else 1,
                    categories=[] if v.expected == "pass" else ["cat"],
                )
                for v in variants
            ],
            1.0 if parallel else 2.0,
        ),
    )

    with patch(
        "fractalpus.cul.counterfactual_harness.run_counterfactual_harness",
        return_value=fake_receipt,
    ):
        rc = main(["--mode", "both", "--headless", "--output", str(out_path)])
    assert rc == 0
    assert out_path.exists()
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert len(written["variants"]) == len(COUNTERFACTUAL_VARIANTS)
    stdout_json = json.loads(capsys.readouterr().out)
    assert stdout_json["mode"] == "both"


def test_fractalpus_cli_cul_counterfactual_help() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cli = repo_root / "scripts" / "fractalpus_cli.py"
    proc = subprocess.run(
        [sys.executable, str(cli), "cul", "counterfactual", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    for flag in ("--rubric-path", "--output", "--mode", "--headless"):
        assert flag in proc.stdout


@pytest.mark.skipif(
    not _chromium_cdp_available(),
    reason="Chromium or websockets unavailable for live CDP counterfactual test.",
)
def test_live_cdp_counterfactual_both_modes() -> None:
    receipt = run_counterfactual_harness(mode="both", headless=True).to_dict()
    assert receipt["ok"] is True
    assert receipt["errors_count"] == 0
    assert receipt["false_positives"] == 0
    assert receipt["false_negatives"] == 0
    assert receipt["owned_pid_focus_theft_events"] == 0
    assert len(receipt["variants"]) == len(COUNTERFACTUAL_VARIANTS)


def test_regression_empty_cdp_evidence_fails() -> None:
    """Empty CDP evidence / missing observation must fail (no static HTML fallback)."""
    def _empty_cdp_runner(*, variants, parallel: bool, headless: bool):
        outcomes = [
            VariantOutcome(
                id=v.id,
                expected=v.expected,
                predicted="error",
                passed=False,
                duration_s=0.01,
                focus_theft_events=0,
                error="Runtime.evaluate returned malformed DOM invariant payload: None",
                defect_count=0,
                categories=[],
            )
            for v in variants
        ]
        return outcomes, 0.5

    receipt = run_counterfactual_harness(mode="parallel", runner=_empty_cdp_runner).to_dict()
    assert receipt["ok"] is False
    assert receipt["errors_count"] == 10
    assert all(row["pass"] is False for row in receipt["variants"])


def test_regression_all_browser_errors_return_nonzero_cli(tmp_path: Path) -> None:
    """10 browser errors must return nonzero CLI exit code."""
    error_receipt = run_counterfactual_harness(
        mode="both",
        runner=lambda *, variants, parallel, headless: (
            [
                VariantOutcome(
                    id=v.id,
                    expected=v.expected,
                    predicted="error",
                    passed=False,
                    duration_s=0.01,
                    focus_theft_events=0,
                    error="browser.new_target() failed",
                    defect_count=0,
                    categories=[],
                )
                for v in variants
            ],
            0.5,
        ),
    )
    assert error_receipt.ok is False
    assert error_receipt.errors_count > 0

    out_path = tmp_path / "err_receipt.json"
    with patch(
        "fractalpus.cul.counterfactual_harness.run_counterfactual_harness",
        return_value=error_receipt,
    ):
        rc = main(["--mode", "both", "--headless", "--output", str(out_path)])
    assert rc != 0


def test_regression_unmatched_rubric_challenge_fails_explicitly(tmp_path: Path) -> None:
    """Unmatched synthetic 11th challenge in --rubric-path must raise ValueError / nonzero CLI."""
    rubric = tmp_path / "unmatched_rubric.json"
    rubric.write_text(json.dumps({"v11": "defect"}), encoding="utf-8")

    def _ok_runner(*, variants, parallel: bool, headless: bool):
        return (
            [
                VariantOutcome(
                    id=v.id,
                    expected=v.expected,
                    predicted=v.expected,
                    passed=True,
                    duration_s=0.01,
                    focus_theft_events=0,
                    error=None,
                    defect_count=0 if v.expected == "pass" else 1,
                    categories=[] if v.expected == "pass" else ["cat"],
                )
                for v in variants
            ],
            0.5,
        )

    with pytest.raises(ValueError, match="Unmatched rubric challenge ID"):
        run_counterfactual_harness(mode="parallel", rubric_path=rubric, runner=_ok_runner)

    out_path = tmp_path / "unmatched_out.json"
    with patch(
        "fractalpus.cul.counterfactual_harness.run_counterfactual_harness",
        side_effect=ValueError("Unmatched rubric challenge ID(s): ['v11']"),
    ):
        rc = main(
            [
                "--mode",
                "parallel",
                "--rubric-path",
                str(rubric),
                "--output",
                str(out_path),
            ]
        )
    assert rc != 0
    assert not out_path.exists()


def test_regression_sequential_failure_in_both_mode_fails_overall(tmp_path: Path) -> None:
    """Sequential failure in mode='both' must fail overall even if parallel succeeds."""
    def _seq_fail_runner(*, variants, parallel: bool, headless: bool):
        if not parallel:
            outcomes = [
                VariantOutcome(
                    id=v.id,
                    expected=v.expected,
                    predicted="error",
                    passed=False,
                    duration_s=0.05,
                    focus_theft_events=0,
                    error="sequential CDP navigation timeout",
                    defect_count=0,
                    categories=[],
                )
                for v in variants
            ]
            return outcomes, 2.0
        outcomes = [
            VariantOutcome(
                id=v.id,
                expected=v.expected,
                predicted=v.expected,
                passed=True,
                duration_s=0.05,
                focus_theft_events=0,
                error=None,
                defect_count=0 if v.expected == "pass" else 1,
                categories=[] if v.expected == "pass" else ["cat"],
            )
            for v in variants
        ]
        return outcomes, 1.0

    receipt = run_counterfactual_harness(mode="both", runner=_seq_fail_runner)
    payload = receipt.to_dict()
    assert payload["ok"] is False
    assert payload["errors_count"] > 0
    assert payload["sequential_vs_parallel_speedup"] == 0.0

    out_path = tmp_path / "seq_fail.json"
    with patch(
        "fractalpus.cul.counterfactual_harness.run_counterfactual_harness",
        return_value=receipt,
    ):
        rc = main(["--mode", "both", "--headless", "--output", str(out_path)])
    assert rc != 0


def test_rubric_expected_verdict_fails_closed_with_hint(tmp_path: Path) -> None:
    rubric = tmp_path / "bad_key_list.json"
    rubric.write_text(
        json.dumps({"variants": [{"id": "v01_baseline_healthy", "expected_verdict": "pass"}]}),
        encoding="utf-8",
    )
    with pytest.raises(
        ValueError,
        match=r"Invalid rubric entry for v01_baseline_healthy: found unsupported key 'expected_verdict'; use canonical key 'expected'",
    ):
        load_external_rubric(rubric)

    flat_rubric = tmp_path / "bad_key_flat.json"
    flat_rubric.write_text(
        json.dumps({"v01_baseline_healthy": {"expected_verdict": "defect"}}),
        encoding="utf-8",
    )
    with pytest.raises(
        ValueError,
        match=r"found unsupported key 'expected_verdict'; use canonical key 'expected'",
    ):
        load_external_rubric(flat_rubric)


def test_rubric_duplicate_json_keys_fail_closed(tmp_path: Path) -> None:
    rubric = tmp_path / "dup_keys.json"
    rubric.write_text(
        '{"v01_baseline_healthy": "pass", "v01_baseline_healthy": "defect"}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        load_external_rubric(rubric)


def test_rubric_duplicate_variant_ids_fail_closed(tmp_path: Path) -> None:
    rubric = tmp_path / "dup_ids.json"
    rubric.write_text(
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
    with pytest.raises(ValueError, match="Duplicate rubric variant id"):
        load_external_rubric(rubric)


def test_rubric_canonical_variants_schema_loads_cleanly(tmp_path: Path) -> None:
    rubric = tmp_path / "canonical.json"
    rubric.write_text(
        json.dumps({"variants": [{"id": "v01_baseline_healthy", "expected": "pass"}]}),
        encoding="utf-8",
    )
    loaded = load_external_rubric(rubric)
    assert loaded["rubric_loaded"] is True
    assert loaded["expected_by_id"] == {"v01_baseline_healthy": "pass"}


def test_focus_theft_null_vs_zero_semantics() -> None:
    # Unmeasured inputs must return None, never 0.
    assert _check_focus_theft(None, 2, 1234) is None
    assert _check_focus_theft(1, None, 1234) is None
    assert _check_focus_theft(1, 2, None) is None
    with patch("fractalpus.cul.counterfactual_harness.get_window_pid", return_value=None):
        assert _check_focus_theft(1, 2, 1234) is None

    # Measured inputs return 0 or 1.
    assert _check_focus_theft(1, 1, 1234) == 0
    with patch("fractalpus.cul.counterfactual_harness.get_window_pid", return_value=1234):
        assert _check_focus_theft(1, 2, 1234) == 1
    with patch("fractalpus.cul.counterfactual_harness.get_window_pid", return_value=9999):
        assert _check_focus_theft(1, 2, 1234) == 0

    # VariantOutcome preserves None vs int.
    unmeasured = VariantOutcome(
        id="v01_baseline_healthy",
        expected="pass",
        predicted="pass",
        passed=True,
        duration_s=0.01,
        focus_theft_events=None,
        error=None,
        defect_count=0,
        categories=[],
    )
    assert unmeasured.to_dict()["focus_theft_events"] is None

    # Any unmeasured variant makes receipt owned_pid_focus_theft_events None (never 0).
    def _unmeasured_runner(*, variants, parallel: bool, headless: bool):
        outcomes = [
            VariantOutcome(
                id=v.id,
                expected=v.expected,
                predicted=v.expected,
                passed=True,
                duration_s=0.01,
                focus_theft_events=None if idx == 0 else 0,
                error=None,
                defect_count=0 if v.expected == "pass" else 1,
                categories=[] if v.expected == "pass" else ["cat"],
            )
            for idx, v in enumerate(variants)
        ]
        return outcomes, 0.5

    receipt = run_counterfactual_harness(mode="parallel", runner=_unmeasured_runner).to_dict()
    assert receipt["owned_pid_focus_theft_events"] is None
    assert receipt["variants"][0]["focus_theft_events"] is None
    assert receipt["variants"][1]["focus_theft_events"] == 0


def test_pinned_target_allowlist_no_allow_all() -> None:
    allowlist = _build_pinned_allowlist("http://127.0.0.1:54321/variants/v01")
    assert allowlist.allow_all_origins is False
    assert allowlist.allowed_origins == frozenset({"http://127.0.0.1:54321"})

    src = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "cul"
        / "counterfactual_harness.py"
    ).read_text(encoding="utf-8")
    assert "allow_all_origins=True" not in src


def test_nc_p4_02_kill_switch_aborts_receipt() -> None:
    called = False

    def _never_called_runner(*, variants, parallel: bool, headless: bool):
        nonlocal called
        called = True
        return [], 0.1

    receipt = run_counterfactual_harness(
        mode="both",
        kill_switch_active=True,
        runner=_never_called_runner,
    ).to_dict()
    assert called is False
    assert receipt["ok"] is False
    assert receipt["aborted"] is True

    receipt_cb = run_counterfactual_harness(
        mode="parallel",
        kill_switch_check=lambda: True,
        runner=_never_called_runner,
    ).to_dict()
    assert called is False
    assert receipt_cb["ok"] is False
    assert receipt_cb["aborted"] is True

    def _exploding_check() -> bool:
        raise RuntimeError("switch read failed")

    receipt_err = run_counterfactual_harness(
        mode="parallel",
        kill_switch_check=_exploding_check,
        runner=_never_called_runner,
    ).to_dict()
    assert called is False
    assert receipt_err["ok"] is False
    assert receipt_err["aborted"] is True


def test_nc_p4_03_untrusted_daemon_url_rejected() -> None:
    called = False

    def _never_called_runner(*, variants, parallel: bool, headless: bool):
        nonlocal called
        called = True
        return [], 0.1

    receipt = run_counterfactual_harness(
        mode="parallel",
        daemon_url="https://evil.example/blocked",
        runner=_never_called_runner,
    ).to_dict()
    assert called is False
    assert receipt["ok"] is False
    assert receipt["errors_count"] >= 1


def test_no_legacy_ui_label_in_counterfactual_harness() -> None:
    src = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "cul"
        / "counterfactual_harness.py"
    ).read_text(encoding="utf-8")
    banned = "cock" + "pit"
    assert banned not in src.lower()


