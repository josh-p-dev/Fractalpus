"""Behavioral tests for WE-2: Swarm ROI forensics, subscription arbitrage receipts, and Pareto frontier."""

from __future__ import annotations

import math

from fractalpus.cost.roi import (
    _as_float,
    compute_cascade_roi,
    compute_s0_s1_vs_s2_savings,
)
from fractalpus.cost.swarm_roi_forensics import analyze_swarm_roi_forensics
from fractalpus.routing.speculative_cascade.pareto_meter import (
    ParetoMeter,
    compare_hosted_vs_subscription_frontier,
    compute_pareto_frontier,
)
from fractalpus.routing.speculative_cascade.receipts import ParetoMeterEntry
from fractalpus.routing.subscription_arbitrage import compute_arbitrage_receipt


def _make_entry(
    entry_id: str,
    *,
    substrate: str,
    cost_usd: float,
    quality_score: float,
    hosted_api: bool,
    latency_ms: float = 50.0,
) -> ParetoMeterEntry:
    return ParetoMeterEntry(
        entry_id=entry_id,
        timestamp_utc="2026-12-31T00:00:00Z",
        task_id=f"task-{entry_id}",
        risk_tier="low",
        selected_substrate=substrate,
        resolved=True,
        final_outcome="act",
        escalation_chain=(substrate,),
        escalation_reasons=(),
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        quality_score=quality_score,
        hosted_api=hosted_api,
        cache_hit=False,
    )


def test_roi_guards_non_finite_floats() -> None:
    assert _as_float(float("nan")) == 0.0
    assert _as_float(float("inf")) == 0.0
    assert _as_float(float("-inf")) == 0.0
    assert _as_float(True) == 0.0
    assert _as_float("0.25") == 0.25


def test_cascade_roi_separates_unmetered_calls_and_coverage() -> None:
    telemetry = {
        "observed": True,
        "tiers": {
            "s0_blood": {
                "calls": 2,
                "observed": True,
                "cost_metered": True,
                "realized_spend_usd": 0.0,
            },
            "s1_jev": {
                "calls": 2,
                "observed": True,
                "cost_metered": True,
                "realized_spend_usd": 0.004,
            },
            "s2b_swarm": {
                "calls": 1,
                "observed": True,
                "cost_metered": False,
                "realized_spend_usd": 0.0,
            },
        },
    }
    roi = compute_cascade_roi(telemetry, force_python=True)
    measured = roi["measured"]
    assert roi["observed"] is True
    assert measured["total_calls"] == 5
    assert measured["unmetered_calls"] == 1
    assert measured["unmetered_tiers"] == ["s2b_swarm"]
    assert math.isclose(measured["cost_coverage_ratio"], 0.8, rel_tol=1e-4)
    assert math.isclose(measured["cost_per_call_usd"], 0.0008, rel_tol=1e-6)

    savings = compute_s0_s1_vs_s2_savings(telemetry)
    assert savings["unmetered_calls"] == 1
    assert math.isclose(savings["cost_per_call_usd"], 0.0008, rel_tol=1e-6)


def test_cascade_roi_unobserved_returns_none_ratios() -> None:
    roi = compute_cascade_roi({"observed": False, "tiers": {}}, force_python=True)
    measured = roi["measured"]
    assert roi["observed"] is False
    assert measured["unmetered_calls"] == 0
    assert measured["cost_coverage_ratio"] is None
    assert measured["cost_per_call_usd"] is None


def test_swarm_roi_forensics_tracks_verified_slices_and_unmetered_attempts() -> None:
    records = [
        {
            "epic": 7204,
            "role": "L3",
            "spend_usd": 0.12,
            "input_tokens": 1000,
            "output_tokens": 500,
            "merged_prs": 1,
            "verified_slices": 3,
            "attempts": 2,
        },
        {
            "epic": 7204,
            "role": "worker",
            "input_tokens": 200,
            "output_tokens": 100,
            "verified": True,
            "attempts": 1,
        },
    ]
    report = analyze_swarm_roi_forensics(records=records)
    totals = report["totals"]
    assert totals["merged_prs"] == 1
    assert totals["verified_slices"] == 4
    assert totals["unmetered_attempts"] == 1
    assert math.isclose(totals["spend_per_merged_pr_usd"], 0.12, rel_tol=1e-6)
    assert math.isclose(totals["spend_per_verified_slice_usd"], 0.03, rel_tol=1e-6)
    assert math.isclose(totals["tokens_per_verified_slice"], 450.0, rel_tol=1e-6)


def test_swarm_roi_forensics_zero_verified_slices_returns_none() -> None:
    report = analyze_swarm_roi_forensics(
        records=[{"epic": 7204, "role": "L3", "spend_usd": 0.05, "attempts": 1}]
    )
    totals = report["totals"]
    assert totals["verified_slices"] == 0
    assert totals["spend_per_verified_slice_usd"] is None
    assert totals["tokens_per_verified_slice"] is None
    assert totals["spend_per_merged_pr_usd"] is None


def test_subscription_arbitrage_receipt_honest_pricing_states() -> None:
    priced = compute_arbitrage_receipt(
        substrate="blood_s0",
        actual_marginal_spend_usd=0.0,
        baseline_api_usd=0.05,
        tokens_used=1200,
        latency_ms=12.3456,
    )
    assert priced["billing_mode"] == "local_s0"
    assert priced["pricing_status"] == "priced"
    assert priced["estimated_savings_usd"] == 0.05
    assert priced["savings_pct"] == 100.0
    assert priced["latency_ms"] == 12.346

    missing_base = compute_arbitrage_receipt(
        substrate="jev_s1",
        actual_marginal_spend_usd=0.002,
        baseline_api_usd=None,
    )
    assert missing_base["billing_mode"] == "hosted_api"
    assert missing_base["pricing_status"] == "missing_baseline"
    assert missing_base["estimated_savings_usd"] is None
    assert missing_base["savings_pct"] is None

    invalid = compute_arbitrage_receipt(
        substrate="jev_s1",
        actual_marginal_spend_usd=float("nan"),
        baseline_api_usd=0.01,
    )
    assert invalid["pricing_status"] == "invalid"
    assert invalid["estimated_savings_usd"] is None


def test_pareto_frontier_filters_non_finite_and_compares_hosted_vs_sub(tmp_path) -> None:
    entries = [
        _make_entry("a", substrate="blood_s0", cost_usd=0.0, quality_score=0.70, hosted_api=False),
        _make_entry("b", substrate="jev_s1", cost_usd=0.01, quality_score=0.85, hosted_api=True),
        _make_entry("c", substrate="deepseek_s2a", cost_usd=0.02, quality_score=0.80, hosted_api=True),
        _make_entry("d", substrate="gemini_s2b", cost_usd=0.0, quality_score=float("nan"), hosted_api=False),
    ]
    frontier = compute_pareto_frontier(entries)
    assert [e.entry_id for e in frontier] == ["a", "b"]

    comp = compare_hosted_vs_subscription_frontier(entries)
    assert comp["combined_frontier_size"] == 2
    assert comp["hosted_api_on_frontier"] == 1
    assert comp["hosted_api_dominated_count"] == 1
    assert comp["subscription_or_local_on_frontier"] == 1
    assert comp["hosted_api_frontier_share"] == 0.5
    assert comp["subscription_or_local_frontier_share"] == 0.5

    meter = ParetoMeter(tmp_path / "pareto.jsonl")
    summary = meter.summarize(entries)
    assert summary["hosted_vs_subscription_pareto"]["combined_frontier_size"] == 2
    assert summary["daily_budget_usd"] is None
