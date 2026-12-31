"""Behavioral tests for WE-3: Compounding Scorecard, Blood Conversion Audit & Pareto Radar."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.telemetry.blood_conversion_audit import (
    audit_blood_conversion,
    summarize_blood_s0_conversion,
)
from fractalpus.telemetry.compounding_scorecard import (
    build_compounding_blood_digest,
    collect_compounding_scorecard,
)
from fractalpus.vitals.pareto_radar import (
    CANONICAL_GEARS,
    SCHEMA_VERSION,
    compute_pareto_radar,
    format_session_banner,
)


def test_summarize_blood_s0_conversion_fail_closed_on_missing_or_zero() -> None:
    empty = summarize_blood_s0_conversion({})
    assert empty["total_crates"] == 0
    assert empty["compilation_coverage_ratio"] is None
    assert empty["active_native_hit_rate"] is None
    assert empty["python_fallback_ratio"] is None
    assert empty["fallback_ratio_status"] == "unmeasured"
    assert empty["counts_consistent"] is True
    assert empty["data_status"] == "missing"


def test_summarize_blood_s0_conversion_flags_inconsistent_counts() -> None:
    report = {
        "ledger_present": True,
        "terminal_event_count": 10,
        "gate_passed": True,
        "summary": {"total_crates": 4, "compiled_crates": 2},
        "domains": {
            "alpha": {
                "total_calls": 10,
                "native_calls": 4,
                "fallback_calls": 2,
            }
        },
    }
    summary = summarize_blood_s0_conversion(report)
    assert summary["compilation_coverage_ratio"] == 0.5
    assert summary["counts_consistent"] is False
    assert summary["fallback_ratio_status"] == "inconsistent"
    assert summary["active_native_hit_rate"] is None
    assert summary["python_fallback_ratio"] is None
    assert summary["data_status"] == "complete"


def test_summarize_blood_s0_conversion_handles_malformed_values() -> None:
    report = {
        "ledger_present": True,
        "terminal_event_count": "not-an-int",
        "summary": {"total_crates": -5, "compiled_crates": True},
        "domains": {
            "bad": {"total_calls": -1, "native_calls": "abc", "fallback_calls": None},
            "good": {"total_calls": 4, "native_calls": 3, "fallback_calls": 1},
            "skip": "not-a-mapping",
        },
    }
    summary = summarize_blood_s0_conversion(report)
    assert summary["total_crates"] == 0
    assert summary["compiled_crates"] == 0
    assert summary["compilation_coverage_ratio"] is None
    assert summary["total_calls"] == 4
    assert summary["active_native_hit_rate"] == 0.75
    assert summary["python_fallback_ratio"] == 0.25
    assert summary["fallback_ratio_status"] == "measured"
    assert summary["counts_consistent"] is True


def test_audit_blood_conversion_missing_ledger_is_unmeasured(tmp_path: Path) -> None:
    report = audit_blood_conversion(tmp_path)
    assert report["ledger_present"] is False
    assert report["terminal_event_count"] == 0
    assert report["summary"]["python_fallback_ratio"] is None
    assert report["summary"]["fallback_ratio_status"] == "unmeasured"


def test_compounding_scorecard_reports_schema_and_missing_metrics(tmp_path: Path) -> None:
    scorecard = collect_compounding_scorecard(tmp_path)
    assert scorecard["schema_version"] == "1.0"
    assert isinstance(scorecard["missing_metrics"], list)
    assert scorecard["missing_metrics"] == scorecard["evidence_summary"]["unmeasured"]
    assert "four_system_cost_roi" in scorecard["missing_metrics"]
    assert scorecard["metrics"]["four_system_cost_roi"]["current"] is None

    digest = build_compounding_blood_digest(tmp_path, scorecard=scorecard)
    assert digest["schema_version"] == "1.0"
    assert digest["data_status"] == "missing"
    assert "blood_s0.crates" in digest["missing_fields"]
    assert "blood_s0.ledger" in digest["missing_fields"]


def test_pareto_radar_cold_start_and_frontier_lists(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    cold = compute_pareto_radar(repo_root=tmp_path, ops_dir=ops_dir)
    assert cold["schema"] == SCHEMA_VERSION
    assert cold["cold_start"] is True
    assert cold["frontier_gears"] == []
    assert cold["dominated_gears"] == []
    assert set(CANONICAL_GEARS).issubset(cold["per_gear"])

    # Write empirical tier outcomes where cruise dominates eco.
    tier_path = ops_dir / "tier_outcomes.jsonl"
    rows = [
        {"gear": "cruise", "first_pass_ci": True, "actual_usd": 0.01, "wall_seconds": 10.0},
        {"gear": "eco", "first_pass_ci": False, "actual_usd": 0.05, "wall_seconds": 25.0},
    ]
    tier_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    warm = compute_pareto_radar(repo_root=tmp_path, ops_dir=ops_dir)
    assert warm["cold_start"] is False
    assert warm["frontier_gears"] == ["cruise"]
    assert warm["dominated_gears"] == ["eco"]
    banner = format_session_banner(warm)
    assert "frontier=[cruise]" in banner
