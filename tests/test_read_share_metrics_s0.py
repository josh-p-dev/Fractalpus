"""Parity and edge-case tests for native_read_share_metrics_bridge."""

from __future__ import annotations

import math

import pytest

from fractalpus.world_fabric.native_read_share_metrics_bridge import (
    score_ledger_summary,
    score_read_share_metrics,
    score_read_share_metrics_stdlib,
)
from fractalpus.world_fabric.read_share_metrics import ReadShareLedger


def test_stdlib_normal_case_exact_math() -> None:
    payload = {
        "total_lookups": 10,
        "hits": 8,
        "stale_read_faults": 2,
        "cross_agent_reuse_hits": 4,
        "solo_hits": 3,
        "active_agents": 3,
        "unique_keys": 2,
        "total_latency_ms": 25.0,
        "total_cold_latency_ms": 100.0,
        "total_cost_usd": 1.0,
        "total_cold_cost_usd": 4.0,
        "bytes_served": 300,
        "cold_baseline_bytes": 1000,
    }
    res = score_read_share_metrics_stdlib(payload)

    assert res["ok"] is True
    assert res["backend"] == "python_stdlib_fallback"
    assert res["valid_hits"] == 6
    assert math.isclose(res["hit_rate_n"], 0.6, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(res["hit_rate_1"], 0.3, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(res["read_share_lift"], 0.3, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(res["cross_agent_reuse_ratio"], 0.5, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(res["fan_out_multiplier"], 3.0, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(res["latency_reduction_pct"], 75.0, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(res["cost_reduction_pct"], 75.0, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(res["coherency_fault_rate"], 0.25, rel_tol=1e-9, abs_tol=1e-9)
    assert res["coherency_verified"] is False
    assert res["bytes_saved"] == 700


def test_stdlib_zero_denominator_edge_cases() -> None:
    payload = {
        "total_lookups": 0,
        "hits": 0,
        "stale_read_faults": 0,
        "cross_agent_reuse_hits": 0,
        "solo_hits": 0,
        "active_agents": 0,
        "unique_keys": 0,
        "total_latency_ms": 0.0,
        "total_cold_latency_ms": 0.0,
        "total_cost_usd": 0.0,
        "total_cold_cost_usd": 0.0,
        "bytes_served": 0,
        "cold_baseline_bytes": 0,
    }
    res = score_read_share_metrics_stdlib(payload)

    assert res["ok"] is True
    assert res["backend"] == "python_stdlib_fallback"
    assert res["valid_hits"] == 0
    assert res["hit_rate_n"] == 0.0
    assert res["hit_rate_1"] == 0.0
    assert res["read_share_lift"] == 0.0
    assert res["cross_agent_reuse_ratio"] == 0.0
    assert res["fan_out_multiplier"] == 1.0
    assert res["latency_reduction_pct"] == 0.0
    assert res["cost_reduction_pct"] == 0.0
    assert res["coherency_fault_rate"] == 0.0
    assert res["coherency_verified"] is True
    assert res["bytes_saved"] == 0


def test_stdlib_clamping_and_negative_inputs() -> None:
    overflow_payload = {
        "total_lookups": 5,
        "hits": 4,
        "stale_read_faults": 7,
        "cross_agent_reuse_hits": 9,
        "solo_hits": 12,
        "active_agents": 2,
        "unique_keys": 0,
        "total_latency_ms": 50.0,
        "total_cold_latency_ms": 100.0,
        "total_cost_usd": 2.0,
        "total_cold_cost_usd": 4.0,
        "bytes_served": 1500,
        "cold_baseline_bytes": 1000,
    }
    res = score_read_share_metrics_stdlib(overflow_payload)

    assert res["valid_hits"] == 0
    assert res["hit_rate_n"] == 0.0
    assert res["hit_rate_1"] == 1.0
    assert res["read_share_lift"] == -1.0
    assert res["cross_agent_reuse_ratio"] == 1.0
    assert res["coherency_fault_rate"] == 1.0
    assert res["coherency_verified"] is False
    assert res["bytes_saved"] == 0

    negative_payload = {
        "total_lookups": -5,
        "hits": -2,
        "stale_read_faults": -1,
        "cross_agent_reuse_hits": -3,
        "solo_hits": -4,
        "active_agents": -1,
        "unique_keys": -2,
        "total_latency_ms": -10.0,
        "total_cold_latency_ms": -20.0,
        "total_cost_usd": -1.0,
        "total_cold_cost_usd": -2.0,
        "bytes_served": -100,
        "cold_baseline_bytes": -50,
    }
    neg_res = score_read_share_metrics_stdlib(negative_payload)

    assert neg_res["valid_hits"] == 0
    assert neg_res["hit_rate_n"] == 0.0
    assert neg_res["hit_rate_1"] == 0.0
    assert neg_res["read_share_lift"] == 0.0
    assert neg_res["cross_agent_reuse_ratio"] == 0.0
    assert neg_res["fan_out_multiplier"] == 1.0
    assert neg_res["coherency_fault_rate"] == 0.0
    assert neg_res["coherency_verified"] is True
    assert neg_res["bytes_saved"] == 0


def test_score_read_share_metrics_prefer_native_false() -> None:
    payload = {
        "total_lookups": 4,
        "hits": 2,
        "stale_read_faults": 0,
        "cross_agent_reuse_hits": 1,
        "solo_hits": 1,
        "active_agents": 2,
        "unique_keys": 2,
        "total_latency_ms": 20.0,
        "total_cold_latency_ms": 40.0,
        "total_cost_usd": 0.5,
        "total_cold_cost_usd": 1.0,
        "bytes_served": 200,
        "cold_baseline_bytes": 400,
    }
    res = score_read_share_metrics(payload, prefer_native=False)
    assert res == score_read_share_metrics_stdlib(payload)
    assert res["backend"] == "python_stdlib_fallback"


def test_score_read_share_metrics_missing_native_binary_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "FRACTALPUS_READ_SHARE_METRICS_S0_BIN",
        "nonexistent_read_share_metrics_s0_binary_placeholder",
    )
    payload = {
        "total_lookups": 6,
        "hits": 3,
        "stale_read_faults": 0,
        "cross_agent_reuse_hits": 2,
        "solo_hits": 1,
        "active_agents": 2,
        "unique_keys": 1,
        "total_latency_ms": 30.0,
        "total_cold_latency_ms": 60.0,
        "total_cost_usd": 1.5,
        "total_cold_cost_usd": 3.0,
        "bytes_served": 500,
        "cold_baseline_bytes": 800,
    }
    res = score_read_share_metrics(payload, prefer_native=True)
    assert res["ok"] is True
    assert res["backend"] == "python_stdlib_fallback"
    assert res == score_read_share_metrics_stdlib(payload)


def test_score_ledger_summary_parity_with_read_share_ledger() -> None:
    ledger = ReadShareLedger()
    ledger.record_lookup(
        "agent-a",
        "key-1",
        hit=False,
        latency_ms=10.0,
        cost_usd=0.10,
        cold_baseline_latency_ms=10.0,
        cold_baseline_cost_usd=0.10,
        bytes_served=100,
        cold_baseline_bytes=100,
    )
    ledger.record_lookup(
        "agent-b",
        "key-1",
        hit=True,
        latency_ms=2.0,
        cost_usd=0.02,
        cold_baseline_latency_ms=10.0,
        cold_baseline_cost_usd=0.10,
        bytes_served=20,
        cold_baseline_bytes=100,
    )
    ledger.record_lookup(
        "agent-a",
        "key-1",
        hit=True,
        latency_ms=2.0,
        cost_usd=0.02,
        cold_baseline_latency_ms=10.0,
        cold_baseline_cost_usd=0.10,
        bytes_served=20,
        cold_baseline_bytes=100,
    )

    summary = ledger.summarize_scaling()
    scored = score_ledger_summary(
        {
            "total_lookups": summary.total_lookups,
            "hits": summary.hits,
            "stale_read_faults": summary.stale_read_faults,
            "cross_agent_reuse_hits": summary.cross_agent_reuse_hits,
            "solo_hits": 1,
            "active_agents": summary.active_agents,
            "unique_keys": summary.unique_keys,
            "total_latency_ms": 14.0,
            "total_cold_latency_ms": 30.0,
            "total_cost_usd": 0.14,
            "total_cold_cost_usd": 0.30,
            "bytes_served": 140,
            "cold_baseline_bytes": summary.cold_baseline_bytes,
        },
        prefer_native=False,
    )

    assert scored["ok"] is True
    assert math.isclose(scored["hit_rate_n"], summary.hit_rate_n, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(scored["hit_rate_1"], summary.hit_rate_1, rel_tol=1e-9, abs_tol=1e-9)
    assert math.isclose(
        scored["read_share_lift"], summary.read_share_lift, rel_tol=1e-9, abs_tol=1e-9
    )
    assert math.isclose(
        scored["cross_agent_reuse_ratio"],
        summary.cross_agent_reuse_ratio,
        rel_tol=1e-9,
        abs_tol=1e-9,
    )
    assert math.isclose(
        scored["latency_reduction_pct"],
        summary.latency_reduction_pct,
        rel_tol=1e-9,
        abs_tol=1e-9,
    )
    assert math.isclose(
        scored["cost_reduction_pct"],
        summary.cost_reduction_pct,
        rel_tol=1e-9,
        abs_tol=1e-9,
    )
    assert math.isclose(
        scored["coherency_fault_rate"],
        summary.coherency_fault_rate,
        rel_tol=1e-9,
        abs_tol=1e-9,
    )
    assert scored["coherency_verified"] is summary.coherency_verified
    assert scored["bytes_saved"] == summary.bytes_saved
