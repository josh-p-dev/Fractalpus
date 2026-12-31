"""Fail-closed edge-case tests for intel provider_router and hook_accelerators."""

from __future__ import annotations

import math

import pytest

from fractalpus.intel.hook_accelerators import (
    compute_compounding_routing_weights,
    distill_trace_candidates,
    record_live_tier_receipt,
    summarize_spooled_output,
    synthesize_lane_briefing,
)
from fractalpus.intel.provider_router import (
    ProviderHealthTracker,
    fetch_endpoints_snapshot,
    select_provider_route,
)


def test_provider_health_tracker_rejects_non_finite_init() -> None:
    with pytest.raises(ValueError):
        ProviderHealthTracker(base_backoff_s=math.nan)
    with pytest.raises(ValueError):
        ProviderHealthTracker(max_backoff_s=math.inf)
    with pytest.raises(ValueError):
        ProviderHealthTracker(aimd_additive_increase=-0.1)


def test_provider_health_tracker_rejects_invalid_quality_deltas() -> None:
    tracker = ProviderHealthTracker()
    for bad in (math.nan, math.inf, -math.inf, -0.1, True):
        with pytest.raises(ValueError):
            tracker.record_success("prov-a", quality_gain=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            tracker.record_quality_failure("prov-a", penalty=bad)  # type: ignore[arg-type]


def test_provider_health_tracker_empty_and_blank_route_pool() -> None:
    tracker = ProviderHealthTracker()
    assert tracker.healthy_providers([]) == []
    assert tracker.healthy_providers(["", "   ", "prov-a"]) == ["prov-a"]


def test_select_provider_route_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        select_provider_route(model="")
    with pytest.raises(ValueError):
        select_provider_route(model="   ")
    for bad_tok in (-1, math.nan, math.inf, True):
        with pytest.raises(ValueError):
            select_provider_route(token_estimate=bad_tok)  # type: ignore[arg-type]
    for bad_lat in (-10, math.nan, math.inf, -math.inf, False):
        with pytest.raises(ValueError):
            select_provider_route(latency_budget_ms=bad_lat)  # type: ignore[arg-type]


def test_fetch_endpoints_snapshot_validates_config() -> None:
    with pytest.raises(ValueError):
        fetch_endpoints_snapshot(model="")
    with pytest.raises(ValueError):
        fetch_endpoints_snapshot(timeout_s=0.0)
    with pytest.raises(ValueError):
        fetch_endpoints_snapshot(timeout_s=math.nan)
    with pytest.raises(ValueError):
        fetch_endpoints_snapshot(cache_ttl_s=-1.0)
    res = fetch_endpoints_snapshot(base_url="not-a-url")
    assert res["ok"] is False
    assert res["offline_fallback"] is True
    assert res["endpoints"] == []


def test_record_live_tier_receipt_rejects_non_finite_or_negative_metrics() -> None:
    for bad in (math.nan, math.inf, -math.inf, -1.0, True):
        with pytest.raises(ValueError):
            record_live_tier_receipt(
                tier="s0",
                action="edge_test",
                latency_ms=bad,  # type: ignore[arg-type]
                success=True,
            )
        with pytest.raises(ValueError):
            record_live_tier_receipt(
                tier="s0",
                action="edge_test",
                latency_ms=1.0,
                cost_usd=bad,  # type: ignore[arg-type]
                success=True,
            )


def test_compute_compounding_routing_weights_ignores_malformed_and_non_finite() -> None:
    receipts = [
        None,
        "malformed-entry",
        42,
        {"tier": "s0", "success": True, "latency_ms": math.nan, "cost_usd": math.inf},
        {"tier": "s0", "success": True, "latency_ms": -5.0, "cost_usd": -1.0},
        {"tier": "s0", "success": True, "latency_ms": True, "cost_usd": False},
        {"tier": "s0", "success": True, "latency_ms": 10.0, "cost_usd": 0.0},
    ]
    report = compute_compounding_routing_weights(receipts=receipts)  # type: ignore[arg-type]
    s0 = report["tiers"]["s0"]
    assert s0["count"] == 4
    assert math.isfinite(s0["avg_latency_ms"])
    assert s0["avg_latency_ms"] == 10.0
    assert s0["total_cost_usd"] == 0.0
    assert all(math.isfinite(w) for w in report["weights"].values())


def test_accelerator_helpers_reject_invalid_bounds() -> None:
    with pytest.raises(ValueError):
        summarize_spooled_output("hello", threshold_bytes=-1)
    with pytest.raises(ValueError):
        summarize_spooled_output("hello", timeout_seconds=0.0)
    with pytest.raises(ValueError):
        synthesize_lane_briefing("hello", max_words=0)
    with pytest.raises(ValueError):
        synthesize_lane_briefing("hello", compact_threshold_words=-1)
    with pytest.raises(ValueError):
        synthesize_lane_briefing("hello", timeout_seconds=math.inf)


def test_distill_trace_candidates_handles_string_payload() -> None:
    out = distill_trace_candidates("not-a-sequence-of-traces", enabled=False)
    assert out["arrival_tablets"] == []
    assert out["smartscripts"] == []
