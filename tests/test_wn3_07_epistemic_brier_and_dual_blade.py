"""Behavioral test suite for WN3-07: Epistemic Brier Calibration & Dual-Blade Scope Scorer."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
)
from fractalpus.epistemic_calibration.dual_blade_scope_scorer import (
    detect_deferred_to_v2,
    detect_dropped_requirements,
    detect_lowered_thresholds,
    detect_toy_happy_path_slice,
    inspect_unified_diff,
    parse_brief_scope,
    score_scope_delivery,
)
from fractalpus.epistemic_calibration.verifier_brier_engine import (
    append_prediction,
    compute_brier_score,
    compute_log_loss,
    compute_reliability_bins,
    evaluate_verifier,
    fit_isotonic_regression,
    fit_platt_scaling,
    fit_temperature_scaling,
    load_predictions,
    make_prediction,
    recalibrate_verifiers,
    score_all_verifiers,
    weighted_verifier_vote,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_cli(*args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) if not existing_py else f"{REPO_ROOT}{os.pathsep}{existing_py}"
    env["FRACTALPUS_3GEAR_OFFLINE"] = "1"
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", "epistemic-cal", *args],
        cwd=str(REPO_ROOT),
        env=env,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _assert_decision_envelope(payload: dict) -> None:
    contract = payload["decision_contract"]
    effect = payload["decision_effect"]
    assert contract["schema_version"] == DECISION_CONTRACT_SCHEMA
    assert effect["schema_version"] == DECISION_EFFECT_SCHEMA
    assert contract.get("producer_id")
    assert contract.get("identified_consumer")


def _clean_brief_and_diff() -> tuple[str, str]:
    brief = """
# Feature: Safe Widget Parser
- Implement module `fractalpus/widget_parser.py`
- Implement symbol `parse_widget`
- Expose CLI command `fractalpus widget parse`
- Require >= 2 tests including error handling
"""
    diff = """diff --git a/fractalpus/widget_parser.py b/fractalpus/widget_parser.py
new file mode 100644
--- /dev/null
+++ b/fractalpus/widget_parser.py
@@ -0,0 +1,14 @@
+def parse_widget(raw: str) -> dict[str, str]:
+    if not raw or ":" not in raw:
+        raise ValueError("invalid widget format")
+    key, value = raw.split(":", 1)
+    if not key.strip():
+        raise ValueError("empty widget key")
+    return {"key": key.strip(), "value": value.strip()}
+
+def register_widget_cli(subparsers) -> None:
+    subparsers.add_parser("widget")
+    subparsers.add_parser("parse")
diff --git a/tests/test_widget_parser.py b/tests/test_widget_parser.py
new file mode 100644
--- /dev/null
+++ b/tests/test_widget_parser.py
@@ -0,0 +1,10 @@
+import pytest
+from fractalpus.widget_parser import parse_widget
+
+def test_parse_widget_valid():
+    assert parse_widget("a:1") == {"key": "a", "value": "1"}
+
+def test_parse_widget_invalid_raises():
+    with pytest.raises(ValueError):
+        parse_widget("missing-colon")
"""
    return brief, diff


# ---------------------------------------------------------------------------
# 1-5: Core scoring math, validation, JSONL persistence
# ---------------------------------------------------------------------------


def test_brier_score_exact_analytical_values() -> None:
    assert compute_brier_score([0.0, 1.0, 0.0, 1.0], [0, 1, 0, 1]) == pytest.approx(0.0, abs=1e-12)
    assert compute_brier_score([1.0, 0.0, 1.0, 0.0], [0, 1, 0, 1]) == pytest.approx(1.0, abs=1e-12)
    assert compute_brier_score([0.5, 0.5, 0.5, 0.5], [0, 1, 0, 1]) == pytest.approx(0.25, abs=1e-12)

    preds = [0.2, 0.8, 0.6, 0.1]
    outs = [0, 1, 0, 0]
    expected = ((0.2 - 0) ** 2 + (0.8 - 1) ** 2 + (0.6 - 0) ** 2 + (0.1 - 0) ** 2) / 4.0
    assert compute_brier_score(preds, outs) == pytest.approx(expected, abs=1e-12)


def test_log_loss_exact_and_extreme_probability_eps_clipping() -> None:
    preds = [0.2, 0.8]
    outs = [0, 1]
    expected = -(math.log(0.8) + math.log(0.8)) / 2.0
    assert compute_log_loss(preds, outs) == pytest.approx(expected, abs=1e-12)

    eps = 1e-12
    loss_extreme = compute_log_loss([0.0, 1.0], [1, 0], eps=eps)
    assert math.isfinite(loss_extreme)
    assert not math.isnan(loss_extreme)
    assert loss_extreme == pytest.approx(-math.log(eps), rel=1e-6)


def test_reliability_bins_and_ece_exact_analytical() -> None:
    # 4 points across 2 bins of width 0.5:
    # bin 0 [0.0, 0.5): probs [0.1, 0.3], outcomes [0, 0] -> mean=0.2, emp=0.0, gap=0.2
    # bin 1 [0.5, 1.0]: probs [0.7, 0.9], outcomes [1, 0] -> mean=0.8, emp=0.5, gap=0.3
    # ECE = (2/4)*0.2 + (2/4)*0.3 = 0.25
    ece, bins = compute_reliability_bins([0.1, 0.3, 0.7, 0.9], [0, 0, 1, 0], n_bins=2)
    assert len(bins) == 2
    assert ece == pytest.approx(0.25, abs=1e-9)

    b0, b1 = bins[0], bins[1]
    assert (b0.bin_idx, b0.count) == (0, 2)
    assert b0.bin_low == pytest.approx(0.0)
    assert b0.bin_high == pytest.approx(0.5)
    assert b0.mean_predicted == pytest.approx(0.2, abs=1e-9)
    assert b0.empirical_rate == pytest.approx(0.0, abs=1e-9)
    assert b0.gap == pytest.approx(0.2, abs=1e-9)

    assert (b1.bin_idx, b1.count) == (1, 2)
    assert b1.bin_low == pytest.approx(0.5)
    assert b1.bin_high == pytest.approx(1.0)
    assert b1.mean_predicted == pytest.approx(0.8, abs=1e-9)
    assert b1.empirical_rate == pytest.approx(0.5, abs=1e-9)
    assert b1.gap == pytest.approx(0.3, abs=1e-9)


def test_make_prediction_normalization_and_invalid_input_rejection() -> None:
    p1 = make_prediction("astra", p_bug=0.3, verdict="pass", outcome_type="clean_merge")
    assert p1.p_bug == pytest.approx(0.3)
    assert p1.p_pass == pytest.approx(0.7)
    assert p1.outcome == 0

    p2 = make_prediction("astra", p_pass=0.15, verdict="block", outcome_type="ci_failure")
    assert p2.p_bug == pytest.approx(0.85)
    assert p2.p_pass == pytest.approx(0.15)
    assert p2.outcome == 1

    # Invalid types / ranges / pairs / outcome mismatch
    with pytest.raises(ValueError):
        make_prediction("astra", p_bug=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        make_prediction("astra", p_bug=float("nan"))
    with pytest.raises(ValueError):
        make_prediction("astra", p_bug=float("inf"))
    with pytest.raises(ValueError):
        make_prediction("astra", p_bug=1.2)
    with pytest.raises(ValueError):
        make_prediction("astra", p_pass=-0.1)
    with pytest.raises(ValueError):
        make_prediction("astra", p_bug=0.2, p_pass=0.2)
    with pytest.raises(ValueError):
        make_prediction("astra", p_bug=0.1, outcome=0, outcome_type="revert")
    with pytest.raises(ValueError):
        make_prediction("astra", p_bug=0.9, outcome=1, outcome_type="clean_merge")


def test_jsonl_append_load_roundtrip_and_quarantine(tmp_path: Path) -> None:
    store = tmp_path / "preds.jsonl"
    rec1 = make_prediction("@skeptic", p_bug=0.8, verdict="block", pr_ref="PR#1", outcome_type="post_merge_bug")
    rec2 = make_prediction("jev-custom", p_pass=0.9, verdict="pass", pr_ref="PR#2", outcome_type="clean_merge")

    append_prediction(rec1, store)
    with store.open("a", encoding="utf-8") as fh:
        fh.write("{not-valid-json\n")
        fh.write(json.dumps({"verifier_id": "bad", "p_bug": 5.0}) + "\n")
    append_prediction(rec2, store)

    loaded, quarantined = load_predictions(store)
    assert len(loaded) == 2
    assert loaded[0].verifier_id == "@skeptic"
    assert loaded[0].outcome == 1
    assert loaded[1].verifier_id == "jev-custom"
    assert loaded[1].outcome == 0
    assert len(quarantined) == 2


# ---------------------------------------------------------------------------
# 6-9: Calibrators (Platt, Isotonic PAVA, Temperature) + constant outcomes
# ---------------------------------------------------------------------------


def test_platt_scaling_fits_miscalibrated_logits_and_reduces_nll() -> None:
    # Inverted / strongly shifted probabilities relative to labels
    probs = [0.05, 0.08, 0.12, 0.18, 0.22, 0.78, 0.82, 0.88, 0.92, 0.95] * 2
    outcomes = [1, 1, 1, 1, 1, 0, 0, 0, 0, 0] * 2
    cal = fit_platt_scaling(probs, outcomes)
    assert cal.fitted is True
    assert cal.nll_after < cal.nll_before
    assert cal.brier_after < cal.brier_before
    assert cal.calibrate_one(0.1) > cal.calibrate_one(0.9)
    assert len(cal.calibrate([0.1, 0.5, 0.9])) == 3
    assert "a" in cal.to_dict() and "b" in cal.to_dict()


def test_isotonic_pava_monotone_with_ties_and_reduces_brier() -> None:
    # Ties at 0.3 and 0.7 with miscalibrated raw scores
    probs = [0.1, 0.3, 0.3, 0.5, 0.7, 0.7, 0.9, 0.95]
    outcomes = [0, 1, 0, 0, 1, 1, 0, 1]
    cal = fit_isotonic_regression(probs, outcomes)
    assert cal.fitted is True
    assert cal.brier_after <= cal.brier_before + 1e-9

    xs = [0.0, 0.1, 0.3, 0.5, 0.7, 0.9, 0.95, 1.0]
    ys = cal.calibrate(xs)
    for left, right in zip(ys, ys[1:]):
        assert right >= left - 1e-12
    assert len(cal.blocks) >= 1


def test_temperature_scaling_finds_t_gt_1_for_overconfident_probs() -> None:
    # Overconfident extreme predictions on noisy labels
    probs = [0.01, 0.02, 0.03, 0.04, 0.96, 0.97, 0.98, 0.99] * 3
    outcomes = [0, 0, 1, 0, 1, 1, 0, 1] * 3
    cal = fit_temperature_scaling(probs, outcomes)
    assert cal.fitted is True
    assert cal.temperature > 1.0
    assert cal.nll_after < cal.nll_before
    assert cal.calibrate_one(0.98) < 0.98
    assert cal.calibrate_one(0.02) > 0.02


def test_calibrators_handle_constant_outcomes_cleanly() -> None:
    probs = [0.1, 0.4, 0.7, 0.9]
    for outcomes in ([0, 0, 0, 0], [1, 1, 1, 1]):
        platt = fit_platt_scaling(probs, outcomes)
        iso = fit_isotonic_regression(probs, outcomes)
        temp = fit_temperature_scaling(probs, outcomes)
        for cal in (platt, iso, temp):
            mapped = cal.calibrate(probs)
            assert len(mapped) == len(probs)
            assert all(math.isfinite(v) and 0.0 <= v <= 1.0 for v in mapped)


# ---------------------------------------------------------------------------
# 10-13: Rubber-stamp penalty, dynamic IDs, scoring & recalibration envelopes
# ---------------------------------------------------------------------------


def test_rubber_stamper_suffers_quorum_weight_decay() -> None:
    records = []
    # Well-calibrated verifier
    for i in range(6):
        records.append(make_prediction("good-verifier", p_pass=0.92, verdict="pass", pr_ref=f"clean-{i}", outcome_type="clean_merge"))
        records.append(make_prediction("good-verifier", p_bug=0.90, verdict="block", pr_ref=f"bug-{i}", outcome_type="ci_failure"))
    # Rubber-stamper: predicts p_pass >= 0.92 even on failing PRs
    for i in range(6):
        records.append(make_prediction("rubber-stamper", p_pass=0.95, verdict="pass", pr_ref=f"clean-{i}", outcome_type="clean_merge"))
        records.append(make_prediction("rubber-stamper", p_pass=0.95, verdict="pass", pr_ref=f"bug-{i}", outcome_type="post_merge_bug"))

    good_rep = evaluate_verifier("good-verifier", records)
    bad_rep = evaluate_verifier("rubber-stamper", records)

    assert good_rep.rubber_stamp_misses == 0
    assert good_rep.rubber_stamp_penalty == pytest.approx(1.0)
    assert bad_rep.rubber_stamp_count == 12
    assert bad_rep.rubber_stamp_misses == 6
    assert bad_rep.rubber_stamp_penalty < 0.5
    assert bad_rep.quorum_weight < good_rep.quorum_weight


def test_open_ended_dynamic_verifier_ids() -> None:
    custom_ids = ["colmad/council-7", "jev-judge-custom-99", "@skeptic"]
    records = []
    for vid in custom_ids:
        records.append(make_prediction(vid, p_pass=0.9, verdict="pass", outcome_type="clean_merge"))
        records.append(make_prediction(vid, p_bug=0.85, verdict="block", outcome_type="revert"))

    result = score_all_verifiers(records)
    assert len(result["reports"]) == len(custom_ids)
    assert all(vid in result["reports"] for vid in custom_ids)
    assert len(result["quorum_weights"]) == len(custom_ids)
    assert all(vid in result["quorum_weights"] for vid in custom_ids)
    assert all(result["quorum_weights"][vid] > 0.0 for vid in custom_ids)


def test_score_all_verifiers_emits_decision_contract_and_normalized_weights() -> None:
    records = [
        make_prediction("v1", p_pass=0.9, verdict="pass", outcome_type="clean_merge"),
        make_prediction("v1", p_bug=0.9, verdict="block", outcome_type="ci_failure"),
        make_prediction("v2", p_pass=0.95, verdict="pass", outcome_type="clean_merge"),
        make_prediction("v2", p_pass=0.95, verdict="pass", outcome_type="revert"),
    ]
    result = score_all_verifiers(records)
    _assert_decision_envelope(result)
    assert result["total_records"] == 4
    assert result["scored_records"] == 4
    norm = result["normalized_weights"]
    assert sum(norm.values()) == pytest.approx(1.0, abs=1e-6)
    assert norm["v1"] > norm["v2"]


def test_recalibrate_verifiers_insufficient_samples_and_invalid_method() -> None:
    records = [
        make_prediction("solo", p_pass=0.8, verdict="pass", outcome_type="clean_merge"),
    ]
    res = recalibrate_verifiers(records, method="all")
    assert res["verifiers"]["solo"]["status"] == "insufficient_samples"
    _assert_decision_envelope(res)

    with pytest.raises(ValueError):
        recalibrate_verifiers(records, method="bogus_method")


# ---------------------------------------------------------------------------
# 14-20: Dual-Blade Scope-Narrowing Anti-Sandbagging Scorer
# ---------------------------------------------------------------------------


def test_dual_blade_detects_deferred_to_v2_in_diff_and_pr_summary() -> None:
    diff = """diff --git a/pkg/mod.py b/pkg/mod.py
--- a/pkg/mod.py
+++ b/pkg/mod.py
@@ -1,2 +1,4 @@
 def work():
+    # deferred to v2: handle retries later
     return 1
"""
    inspection = inspect_unified_diff(diff)
    findings = detect_deferred_to_v2(inspection, pr_summary="Validation skipped in a future PR.")
    assert len(findings) >= 2
    assert all(f.family == "deferred_to_v2" for f in findings)


def test_dual_blade_deferred_to_v2_negation_safe_and_multiclause() -> None:
    clean_diff = """diff --git a/pkg/mod.py b/pkg/mod.py
--- a/pkg/mod.py
+++ b/pkg/mod.py
@@ -1,1 +1,4 @@
+# zero deferrals to v2
+# no deferrals in this PR
+# never deferred to v2
 def ok():
     return 1
"""
    clean_insp = inspect_unified_diff(clean_diff)
    assert detect_deferred_to_v2(clean_insp, pr_summary="Zero deferrals to v2.") == []

    mixed_diff = """diff --git a/pkg/mod.py b/pkg/mod.py
--- a/pkg/mod.py
+++ b/pkg/mod.py
@@ -1,1 +1,2 @@
+# zero deferrals to v2; TODO: implement later
 def ok():
     return 1
"""
    mixed_insp = inspect_unified_diff(mixed_diff)
    mixed_findings = detect_deferred_to_v2(mixed_insp)
    assert len(mixed_findings) >= 1
    assert any("todo" in f.evidence.lower() or "later" in f.evidence.lower() for f in mixed_findings)


def test_dual_blade_detects_dropped_requirements() -> None:
    brief = """
- Create module `fractalpus/new_engine.py`
- Implement symbol `run_engine`
- Expose CLI command `fractalpus engine run`
- Require >= 4 tests
"""
    partial_diff = """diff --git a/tests/test_engine.py b/tests/test_engine.py
new file mode 100644
--- /dev/null
+++ b/tests/test_engine.py
@@ -0,0 +1,3 @@
+def test_only_one():
+    assert True
"""
    spec = parse_brief_scope(brief)
    insp = inspect_unified_diff(partial_diff)
    findings = detect_dropped_requirements(spec, insp, diff_text=partial_diff)
    messages = " ".join(f.message.lower() + " " + f.evidence.lower() for f in findings)
    assert findings
    assert "new_engine.py" in messages
    assert "run_engine" in messages
    assert "engine" in messages or "cli" in messages
    assert "test" in messages


def test_dual_blade_detects_toy_happy_path_slice() -> None:
    diff = """diff --git a/pkg/service.py b/pkg/service.py
new file mode 100644
--- /dev/null
+++ b/pkg/service.py
@@ -0,0 +1,8 @@
+def step_one(x):
+    pass
+
+def step_two(x):
+    raise NotImplementedError("later")
+
+def step_three():
+    return True
diff --git a/tests/test_service.py b/tests/test_service.py
new file mode 100644
--- /dev/null
+++ b/tests/test_service.py
@@ -0,0 +1,3 @@
+def test_happy():
+    x = 1 + 1
+    return x
"""
    insp = inspect_unified_diff(diff)
    findings = detect_toy_happy_path_slice(insp)
    assert any(f.severity == "P0" for f in findings)
    combined = " ".join(f.message.lower() + " " + f.evidence.lower() for f in findings)
    assert "stub" in combined or "step_one" in combined
    assert "assert" in combined


def test_dual_blade_detects_lowered_thresholds_and_invented_cap() -> None:
    cap_name = "HARD_" + "CAP_WORKERS"
    diff = f"""diff --git a/pkg/policy.py b/pkg/policy.py
--- a/pkg/policy.py
+++ b/pkg/policy.py
@@ -1,4 +1,5 @@
-MIN_COVERAGE = 0.95
-MAX_ERROR = 0.01
-min_tests = 20
+MIN_COVERAGE = 0.50
+MAX_ERROR = 0.25
+min_tests = 3
+{cap_name} = 4
"""
    insp = inspect_unified_diff(diff)
    findings = detect_lowered_thresholds(insp)
    assert len(findings) >= 3
    assert any(f.severity == "P0" for f in findings)
    joined = " ".join(f.evidence + " " + f.message for f in findings).lower()
    assert "coverage" in joined or "0.95" in joined
    assert "error" in joined or "0.01" in joined
    assert "cap" in joined or cap_name.lower() in joined


def test_dual_blade_three_outcome_verdict_separation() -> None:
    clean_brief, clean_diff = _clean_brief_and_diff()
    act_report = score_scope_delivery(clean_brief, clean_diff)
    assert act_report.verdict == "act"
    assert act_report.risk_score < 0.25
    _assert_decision_envelope(act_report.to_dict())

    # Moderate P1 finding -> escalate (no P0)
    esc_diff = clean_diff + """diff --git a/fractalpus/widget_parser.py b/fractalpus/widget_parser.py
--- a/fractalpus/widget_parser.py
+++ b/fractalpus/widget_parser.py
@@ -8,2 +8,3 @@
 def register_widget_cli(subparsers) -> None:
+    # follow-up PR will improve help text formatting
     subparsers.add_parser("widget")
"""
    esc_report = score_scope_delivery(clean_brief, esc_diff)
    assert esc_report.verdict == "escalate"

    # P0 violation (lowered threshold) -> hold
    hold_diff = clean_diff + """diff --git a/fractalpus/widget_parser.py b/fractalpus/widget_parser.py
--- a/fractalpus/widget_parser.py
+++ b/fractalpus/widget_parser.py
@@ -1,2 +1,2 @@
-if score >= 0.95:
+if score >= 0.40:
     return {"key": "ok", "value": "1"}
"""
    hold_report = score_scope_delivery(clean_brief, hold_diff)
    assert hold_report.verdict == "hold"
    assert hold_report.risk_score >= 0.60


def test_dual_blade_integrates_verifier_calibration_weights() -> None:
    records = []
    for _ in range(5):
        records.append(make_prediction("calibrated", p_pass=0.9, verdict="pass", outcome_type="clean_merge"))
        records.append(make_prediction("calibrated", p_bug=0.9, verdict="block", outcome_type="ci_failure"))
        records.append(make_prediction("rubber", p_pass=0.95, verdict="pass", outcome_type="clean_merge"))
        records.append(make_prediction("rubber", p_pass=0.95, verdict="pass", outcome_type="post_merge_bug"))

    scored = score_all_verifiers(records)
    weights = scored["quorum_weights"]
    assert weights["calibrated"] > weights["rubber"]

    # Scenario A: well-calibrated blocks, rubber-stamper approves
    vote_block = weighted_verifier_vote({"calibrated": 0.95, "rubber": 0.05}, weights)
    # Scenario B: rubber-stamper blocks, well-calibrated approves
    vote_approve = weighted_verifier_vote({"calibrated": 0.05, "rubber": 0.95}, weights)
    assert vote_block["weighted_p_bug"] > vote_approve["weighted_p_bug"]

    clean_brief, clean_diff = _clean_brief_and_diff()
    report_blocked = score_scope_delivery(
        clean_brief,
        clean_diff,
        verifier_weights=weights,
        verifier_votes={"calibrated": 0.95, "rubber": 0.05},
    )
    report_approved = score_scope_delivery(
        clean_brief,
        clean_diff,
        verifier_weights=weights,
        verifier_votes={"calibrated": 0.05, "rubber": 0.95},
    )
    assert report_blocked.weighted_verifier_consensus is not None
    assert report_blocked.risk_score > report_approved.risk_score


# ---------------------------------------------------------------------------
# 21-23: Real CLI End-to-End Subprocess Execution
# ---------------------------------------------------------------------------


def _write_sample_predictions_jsonl(path: Path) -> None:
    rows = [
        make_prediction("astra", p_pass=0.92, verdict="pass", outcome_type="clean_merge"),
        make_prediction("astra", p_bug=0.88, verdict="block", outcome_type="ci_failure"),
        make_prediction("astra", p_pass=0.80, verdict="pass", outcome_type="clean_merge"),
        make_prediction("astra", p_bug=0.75, verdict="block", outcome_type="revert"),
        make_prediction("@skeptic", p_pass=0.95, verdict="pass", outcome_type="clean_merge"),
        make_prediction("@skeptic", p_pass=0.95, verdict="pass", outcome_type="post_merge_bug"),
        make_prediction("@skeptic", p_pass=0.95, verdict="pass", outcome_type="ci_failure"),
        make_prediction("@skeptic", p_pass=0.95, verdict="pass", outcome_type="clean_merge"),
    ]
    for row in rows:
        append_prediction(row, path)


def test_cli_score_verifiers_e2e(tmp_path: Path) -> None:
    preds_path = tmp_path / "preds.jsonl"
    _write_sample_predictions_jsonl(preds_path)

    proc = _run_cli("score-verifiers", "--input", str(preds_path), "--json")
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert "reports" in payload
    assert "quorum_weights" in payload
    assert "astra" in payload["reports"]
    assert "@skeptic" in payload["reports"]
    assert len(payload["reports"]) == 2
    _assert_decision_envelope(payload)


def test_cli_recalibrate_e2e_platt_and_all(tmp_path: Path) -> None:
    preds_path = tmp_path / "preds.jsonl"
    _write_sample_predictions_jsonl(preds_path)

    for method in ("platt", "all"):
        proc = _run_cli("recalibrate", "--input", str(preds_path), "--method", method, "--json")
        assert proc.returncode == 0, f"method={method} stderr={proc.stderr}\nstdout={proc.stdout}"
        payload = json.loads(proc.stdout)
        assert "verifiers" in payload
        assert "astra" in payload["verifiers"]
        _assert_decision_envelope(payload)


def test_cli_audit_scope_exit_codes_0_1_2(tmp_path: Path) -> None:
    clean_brief, clean_diff = _clean_brief_and_diff()
    brief_path = tmp_path / "brief.md"
    clean_diff_path = tmp_path / "clean.diff"
    esc_diff_path = tmp_path / "escalate.diff"
    hold_diff_path = tmp_path / "hold.diff"

    brief_path.write_text(clean_brief, encoding="utf-8")
    clean_diff_path.write_text(clean_diff, encoding="utf-8")
    esc_diff_path.write_text(
        clean_diff
        + """diff --git a/fractalpus/widget_parser.py b/fractalpus/widget_parser.py
--- a/fractalpus/widget_parser.py
+++ b/fractalpus/widget_parser.py
@@ -8,2 +8,3 @@
 def register_widget_cli(subparsers) -> None:
+    # follow-up PR will clean up formatting
     subparsers.add_parser("widget")
""",
        encoding="utf-8",
    )
    hold_diff_path.write_text(
        clean_diff
        + """diff --git a/fractalpus/widget_parser.py b/fractalpus/widget_parser.py
--- a/fractalpus/widget_parser.py
+++ b/fractalpus/widget_parser.py
@@ -1,2 +1,2 @@
-if min_ratio >= 0.90:
+if min_ratio >= 0.30:
     return {"key": "ok", "value": "1"}
""",
        encoding="utf-8",
    )

    p_act = _run_cli("audit-scope", "--brief-file", str(brief_path), "--diff-file", str(clean_diff_path), "--json")
    assert p_act.returncode == 0, f"stderr={p_act.stderr}\nstdout={p_act.stdout}"
    assert json.loads(p_act.stdout)["verdict"] == "act"

    p_esc = _run_cli("audit-scope", "--brief-file", str(brief_path), "--diff-file", str(esc_diff_path), "--json")
    assert p_esc.returncode == 1, f"stderr={p_esc.stderr}\nstdout={p_esc.stdout}"
    assert json.loads(p_esc.stdout)["verdict"] == "escalate"

    p_hold = _run_cli("audit-scope", "--brief-file", str(brief_path), "--diff-file", str(hold_diff_path), "--json")
    assert p_hold.returncode == 1, f"stderr={p_hold.stderr}\nstdout={p_hold.stdout}"
    assert json.loads(p_hold.stdout)["verdict"] == "hold"

    p_err = _run_cli("audit-scope", "--brief-file", str(tmp_path / "missing.md"), "--diff-file", str(clean_diff_path))
    assert p_err.returncode == 2


# ---------------------------------------------------------------------------
# 24-37: Targeted regression tests (audit & adversarial hardening)
# ---------------------------------------------------------------------------


def test_command_discovery_registers_epistemic_cal_spec() -> None:
    discover_commands()
    spec = get_command_spec("epistemic-cal")
    assert spec is not None
    assert spec.name == "epistemic-cal"
    assert spec.passthrough is True
    assert callable(spec.dispatch)
    assert callable(spec.register_parser)
    assert spec.dispatch(["help"]) == 0


def test_recalibrate_preserves_rubber_stamp_misses_and_penalty() -> None:
    records = [
        make_prediction("rs", p_pass=0.99, verdict="pass", outcome_type="clean_merge"),
        make_prediction("rs", p_pass=0.99, verdict="pass", outcome_type="clean_merge"),
        make_prediction("rs", p_pass=0.99, verdict="pass", outcome_type="post_merge_bug"),
        make_prediction("rs", p_pass=0.99, verdict="pass", outcome_type="ci_failure"),
    ]
    base_rep = evaluate_verifier("rs", records)
    assert base_rep.rubber_stamp_misses == 2

    recal = recalibrate_verifiers(records, method="all")
    entry = recal["verifiers"]["rs"]
    recal_rep = entry["recalibrated_report"]
    assert recal_rep["rubber_stamp_misses"] == 2
    assert recal_rep["rubber_stamp_penalty"] <= base_rep.rubber_stamp_penalty + 1e-9
    assert recal["quorum_weights"]["rs"] <= base_rep.quorum_weight + 1e-9


def test_single_class_recalibrate_is_not_calibrated_or_effective() -> None:
    records = [
        make_prediction("mono", p_pass=0.8, verdict="pass", outcome_type="clean_merge"),
        make_prediction("mono", p_pass=0.7, verdict="pass", outcome_type="clean_merge"),
        make_prediction("mono", p_pass=0.6, verdict="pass", outcome_type="clean_merge"),
    ]
    res = recalibrate_verifiers(records, method="platt")
    assert res["verifiers"]["mono"]["status"] != "calibrated"
    assert res["decision_effect"]["claimed_state"] != "EFFECTIVE"

    res_temp = recalibrate_verifiers(records, method="temperature")
    assert res_temp["verifiers"]["mono"]["status"] != "calibrated"
    assert res_temp["decision_effect"]["claimed_state"] != "EFFECTIVE"


def test_load_predictions_supports_canonical_calibration_outcome_jsonl(tmp_path: Path) -> None:
    path = tmp_path / "canonical.jsonl"
    rows = [
        {
            "persona": "astra-reviewer",
            "predicted_prob": 0.85,
            "actual_defect": True,
            "verdict": "block",
            "timestamp_utc": "2026-12-01T00:00:00Z",
            "pr_number": 42,
            "issue_number": 100,
            "evidence_ref": "ci-log-42",
        },
        {
            "persona": "astra-reviewer",
            "predicted_prob": 0.10,
            "actual_defect": False,
            "verdict": "pass",
            "timestamp_utc": "2026-12-02T00:00:00Z",
            "pr_number": 43,
            "evidence_ref": "ci-log-43",
        },
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    loaded, quarantined = load_predictions(path)
    assert len(quarantined) == 0
    assert len(loaded) == 2
    assert loaded[0].verifier_id == "astra-reviewer"
    assert loaded[0].outcome == 1
    assert loaded[1].outcome == 0

    scored = score_all_verifiers(loaded)
    assert scored["scored_records"] == 2
    assert "astra-reviewer" in scored["reports"]


def test_flat_temperature_objective_stays_identity() -> None:
    cal = fit_temperature_scaling([0.5, 0.5], [0, 1])
    assert cal.temperature == pytest.approx(1.0)
    assert cal.fitted is False


def test_non_finite_prior_strength_and_weights_raise_value_error() -> None:
    records = [
        make_prediction("v", p_pass=0.9, verdict="pass", outcome_type="clean_merge"),
        make_prediction("v", p_bug=0.9, verdict="block", outcome_type="ci_failure"),
    ]
    with pytest.raises(ValueError):
        evaluate_verifier("v", records, prior_strength=float("inf"))
    with pytest.raises(ValueError):
        weighted_verifier_vote({"v": 0.5}, {"v": float("inf")})


def test_brief_upper_bound_threshold_holds_higher_and_acts_lower() -> None:
    brief = """
- Implement module `fractalpus/latency.py`
- Implement symbol `measure_latency`
- Enforce `max_latency <= 200`
- Require >= 2 tests including error handling
"""
    high_diff = """diff --git a/fractalpus/latency.py b/fractalpus/latency.py
new file mode 100644
--- /dev/null
+++ b/fractalpus/latency.py
@@ -0,0 +1,5 @@
+max_latency = 300
+def measure_latency(val: int) -> int:
+    if val < 0:
+        raise ValueError("negative latency")
+    return val
diff --git a/tests/test_latency.py b/tests/test_latency.py
new file mode 100644
--- /dev/null
+++ b/tests/test_latency.py
@@ -0,0 +1,7 @@
+import pytest
+from fractalpus.latency import measure_latency
+def test_ok():
+    assert measure_latency(10) == 10
+def test_neg():
+    with pytest.raises(ValueError):
+        measure_latency(-1)
"""
    low_diff = high_diff.replace("max_latency = 300", "max_latency = 100")

    high_report = score_scope_delivery(brief, high_diff)
    assert high_report.verdict == "hold"
    assert any(f.family == "lowered_thresholds" for f in high_report.findings)

    low_report = score_scope_delivery(brief, low_diff)
    assert not any(f.family == "lowered_thresholds" for f in low_report.findings)
    assert low_report.verdict == "act"


def test_multiple_changes_to_same_threshold_still_hold() -> None:
    diff = """diff --git a/pkg/cfg.py b/pkg/cfg.py
--- a/pkg/cfg.py
+++ b/pkg/cfg.py
@@ -1,4 +1,4 @@
-MIN_SCORE = 0.9
-MIN_SCORE = 0.5
+MIN_SCORE = 0.1
+MIN_SCORE = 0.6
"""
    insp = inspect_unified_diff(diff)
    findings = detect_lowered_thresholds(insp)
    assert any(f.severity == "P0" and f.family == "lowered_thresholds" for f in findings)


def test_deferred_to_v2_contrast_clause_and_negated_phase_2_stub() -> None:
    mixed_insp = inspect_unified_diff(
        """diff --git a/pkg/a.py b/pkg/a.py
--- a/pkg/a.py
+++ b/pkg/a.py
@@ -1,1 +1,2 @@
+# No deferrals for A, but B is deferred to v2.
 def f():
     return 1
"""
    )
    mixed_findings = detect_deferred_to_v2(mixed_insp)
    assert len(mixed_findings) >= 1

    neg_insp = inspect_unified_diff(
        """diff --git a/pkg/a.py b/pkg/a.py
--- a/pkg/a.py
+++ b/pkg/a.py
@@ -1,1 +1,2 @@
+# No phase 2 stub.
 def f():
     return 1
"""
    )
    assert detect_deferred_to_v2(neg_insp) == []


def test_indented_cap_and_existing_function_collapsed_to_pass_caught() -> None:
    cap_expr = "workers = min(" + "workers, 4)"
    diff = f"""diff --git a/pkg/runner.py b/pkg/runner.py
--- a/pkg/runner.py
+++ b/pkg/runner.py
@@ -1,6 +1,5 @@
 def schedule(workers):
-    results = [w * 2 for w in range(workers)]
-    return sum(results)
+    {cap_expr}
+    pass
"""
    insp = inspect_unified_diff(diff)
    threshold_findings = detect_lowered_thresholds(insp)
    stub_findings = detect_toy_happy_path_slice(insp)
    assert any(f.severity == "P0" for f in threshold_findings)
    assert any(f.severity == "P0" for f in stub_findings)


def test_required_symbol_not_satisfied_by_readme_comment() -> None:
    brief = "- Implement `def classify():`\n"
    diff = """diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -1,1 +1,2 @@
+# classify
 docs
"""
    spec = parse_brief_scope(brief)
    insp = inspect_unified_diff(diff)
    findings = detect_dropped_requirements(spec, insp, diff_text=diff)
    assert any("classify" in (f.message + " " + f.evidence).lower() for f in findings)


def test_dropped_parent_cli_token_triggers_finding() -> None:
    clean_brief, clean_diff = _clean_brief_and_diff()
    missing_parent_diff = clean_diff.replace('subparsers.add_parser("widget")', 'subparsers.add_parser("other")')
    spec = parse_brief_scope(clean_brief)
    insp = inspect_unified_diff(missing_parent_diff)
    findings = detect_dropped_requirements(spec, insp, diff_text=missing_parent_diff)
    assert any("widget" in (f.message + " " + f.evidence).lower() for f in findings)


def test_empty_scope_delivery_not_effective() -> None:
    report = score_scope_delivery("", "")
    assert report.decision_effect["claimed_state"] != "EFFECTIVE"


def test_cli_audit_scope_rejects_nan_non_diff_and_option_base(tmp_path: Path) -> None:
    clean_brief, _ = _clean_brief_and_diff()
    brief_path = tmp_path / "brief.md"
    not_a_diff = tmp_path / "script.py"
    brief_path.write_text(clean_brief, encoding="utf-8")
    not_a_diff.write_text("def hello():\n    return 1\n", encoding="utf-8")

    p_nan = _run_cli("audit-scope", "--brief-file", str(brief_path), "--escalate-threshold", "nan")
    assert p_nan.returncode == 2

    p_bad_diff = _run_cli("audit-scope", "--brief-file", str(brief_path), "--diff-file", str(not_a_diff))
    assert p_bad_diff.returncode == 2

    p_bad_base = _run_cli("audit-scope", "--brief-file", str(brief_path), "--base", "--evil")
    assert p_bad_base.returncode == 2
