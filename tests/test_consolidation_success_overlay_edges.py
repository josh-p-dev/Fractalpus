"""Behavioral edge tests for expensive_success and overlay_evolver fail-closed validation."""

from __future__ import annotations

import hashlib
import math
from pathlib import Path

from fractalpus.consolidation.expensive_success import (
    _is_successful_record,
    _percentile,
    _safe_float,
    evaluate_expensive_success,
    fit_pareto_cost_band,
    scan_expensive_successes,
)
from fractalpus.consolidation.overlay_evolver import (
    EXIT_REGRESSION,
    OverlayProposal,
    compare_release_receipts,
    evaluate_and_gate_overlay,
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_proposal(
    *,
    overlay_id: str = "safe-test-overlay",
    instructions: str = "Prefer concise targeted checks.\n",
) -> OverlayProposal:
    digest = _sha256(instructions)
    return OverlayProposal(
        proposal_id="prop-edge-1",
        overlay_id=overlay_id,
        version=1,
        state="PROPOSED",
        base_role_affinity="builder",
        applicability_task_families=["python_tests"],
        non_applicability_bounds=["no_immutable_rail_edits"],
        instructions=instructions,
        instructions_sha256=digest,
        boundary_firewall_receipt_sha256="0" * 64,
        reason="edge validation test",
        expiry_utc="2027-01-01T00:00:00Z",
    )


def test_safe_float_rejects_nan_and_inf() -> None:
    assert _safe_float(float("nan"), default=7.0) == 7.0
    assert _safe_float(float("inf"), default=7.0) == 7.0
    assert _safe_float(float("-inf"), default=7.0) == 7.0
    assert _safe_float(True, default=7.0) == 7.0
    assert _safe_float("3.5", default=0.0) == 3.5


def test_percentile_ignores_non_finite_values() -> None:
    result = _percentile([1.0, float("nan"), float("inf"), float("-inf"), 5.0], 0.5)
    assert math.isfinite(result)
    assert result == 3.0
    assert _percentile([float("nan"), float("inf")], 0.75) == 0.0
    assert _percentile([2.0, 4.0], float("nan")) == 2.0


def test_is_successful_record_rejects_bool_exit_code_false() -> None:
    assert _is_successful_record({"exit_code": False}) is False
    assert _is_successful_record({"exit_code": 0}) is True
    assert _is_successful_record({"merged": True}) is True


def test_evaluate_expensive_success_fails_closed_on_invalid_judge_verdict_type() -> None:
    band = fit_pareto_cost_band([{"exit_code": 0, "retries": 0, "turns": 2, "tokens": 500}])
    record = {"task_id": "t-1", "exit_code": 0, "retries": 5, "turns": 20, "tokens": 50000}
    res = evaluate_expensive_success(record, judge_fn=lambda _p: "not-a-mapping", pareto_band=band)  # type: ignore[arg-type,return-value]
    assert res["decision"] == "escalate"
    assert res["outcome"] == "escalate"
    assert res["judge_status"] == "judge_invalid_verdict_type"


def test_scan_expensive_successes_does_not_silently_truncate_findings(tmp_path: Path) -> None:
    records = [
        {"task_id": "ok-base", "exit_code": 0, "retries": 0, "turns": 1, "tokens": 100}
        for _ in range(100)
    ] + [
        {"task_id": f"exp-{i}", "exit_code": 0, "retries": 10, "turns": 50, "tokens": 90000}
        for i in range(30)
    ]
    report = scan_expensive_successes(tmp_path, records=records)
    assert report["expensive_success_count"] == 30
    assert len(report["findings"]) == 30


def test_compare_release_receipts_fails_closed_on_nan_and_inf() -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), True, "bad"):
        res = compare_release_receipts(
            {"aggregate_pass_rate": 0.9, "critical_checks_ok": True},
            {"aggregate_pass_rate": bad, "critical_checks_ok": True},
        )
        assert res.regressed is True
        assert res.exit_code == EXIT_REGRESSION
        assert "invalid_pass_rate" in res.critical_regressions


def test_overlay_gate3_fails_closed_on_non_mapping_evaluator_output(tmp_path: Path) -> None:
    proposal = _make_proposal()
    res = evaluate_and_gate_overlay(
        proposal,
        ops_dir=tmp_path,
        arena_evaluator=lambda _p: "invalid",  # type: ignore[arg-type,return-value]
        dry_run=True,
    )
    assert res.approved is False
    assert res.arena_regressed is True
    assert res.exit_code == EXIT_REGRESSION
    assert res.rejection_reason == "arena_evaluator_invalid_verdict_type"


def test_overlay_gate3_fails_closed_on_evaluator_exception(tmp_path: Path) -> None:
    def _boom(_p: OverlayProposal) -> dict[str, object]:
        raise RuntimeError("evaluator crashed")

    proposal = _make_proposal()
    res = evaluate_and_gate_overlay(
        proposal,
        ops_dir=tmp_path,
        arena_evaluator=_boom,
        dry_run=True,
    )
    assert res.approved is False
    assert res.arena_regressed is True
    assert res.exit_code == EXIT_REGRESSION
    assert res.rejection_reason == "arena_evaluator_error:RuntimeError"


def test_overlay_gate3_fails_closed_on_nan_pass_rate_and_nonzero_exit(tmp_path: Path) -> None:
    proposal = _make_proposal()
    nan_res = evaluate_and_gate_overlay(
        proposal,
        ops_dir=tmp_path,
        arena_evaluator=lambda _p: {"baseline_pass_rate": 0.9, "candidate_pass_rate": float("nan")},
        dry_run=True,
    )
    assert nan_res.approved is False
    assert nan_res.exit_code == EXIT_REGRESSION
    assert nan_res.rejection_reason == "arena_regression:invalid_pass_rate"

    proposal2 = _make_proposal(overlay_id="safe-test-overlay-2")
    exit_res = evaluate_and_gate_overlay(
        proposal2,
        ops_dir=tmp_path,
        arena_evaluator=lambda _p: {"baseline_pass_rate": 0.9, "candidate_pass_rate": 0.95, "exit_code": 1},
        dry_run=True,
    )
    assert exit_res.approved is False
    assert exit_res.exit_code == EXIT_REGRESSION
