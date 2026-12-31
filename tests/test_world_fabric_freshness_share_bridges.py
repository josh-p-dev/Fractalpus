"""Behavioral pytest suite for world_fabric freshness_decay and read_share_metrics bridges."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from fractalpus.world_fabric.native_freshness_decay_bridge import (
    evaluate_entry_freshness,
    score_freshness_decay,
    score_freshness_decay_stdlib,
)
from fractalpus.world_fabric.native_read_share_metrics_bridge import (
    score_ledger_summary,
    score_read_share_metrics,
    score_read_share_metrics_stdlib,
)


class TestFreshnessDecayBridge:
    """Tests for fractalpus.world_fabric.native_freshness_decay_bridge."""

    def test_fresh_and_stable_returns_hit_fresh(self) -> None:
        result = score_freshness_decay_stdlib(
            {
                "base_confidence": 0.95,
                "source": "jev",
                "elapsed_seconds": 0.0,
                "pixel_delta_magnitude": 0.0,
                "focus_transitions": 0,
                "input_mutations": 0,
            }
        )
        assert result["ok"] is True
        assert result["backend"] == "python_stdlib_fallback"
        assert result["decision"] == "hit_fresh"
        assert result["reason"] == "fresh_and_stable"
        assert result["effective_confidence"] == pytest.approx(0.95)
        assert result["age_factor"] == pytest.approx(1.0)
        assert result["pixel_penalty"] == pytest.approx(0.0)
        assert result["focus_penalty"] == pytest.approx(0.0)
        assert result["input_penalty"] == pytest.approx(0.0)

    @pytest.mark.parametrize(
        ("overrides", "expected_reason_part"),
        [
            ({"focus_transitions": 1}, "focus_transition"),
            ({"input_mutations": 1}, "input_mutation"),
            ({"pixel_delta_magnitude": 0.05}, "pixel_perturbation"),
        ],
    )
    def test_perturbation_returns_verify_gear1(
        self, overrides: dict[str, object], expected_reason_part: str
    ) -> None:
        payload: dict[str, object] = {
            "base_confidence": 0.99,
            "source": "jev",
            "elapsed_seconds": 0.0,
            "pixel_delta_magnitude": 0.0,
            "focus_transitions": 0,
            "input_mutations": 0,
        }
        payload.update(overrides)
        result = score_freshness_decay_stdlib(payload)
        assert result["ok"] is True
        assert result["decision"] == "verify_gear1"
        assert expected_reason_part in result["reason"]

    @pytest.mark.parametrize(
        ("overrides", "expected_reason_part"),
        [
            ({"pixel_delta_magnitude": 0.45}, "pixel_delta_evict_threshold"),
            ({"focus_transitions": 3}, "focus_evict_threshold"),
            ({"input_mutations": 2}, "input_evict_threshold"),
            ({"base_confidence": 0.30}, "below_verify_threshold"),
        ],
    )
    def test_thresholds_and_low_confidence_return_evict_stale(
        self, overrides: dict[str, object], expected_reason_part: str
    ) -> None:
        payload: dict[str, object] = {
            "base_confidence": 0.95,
            "source": "jev",
            "elapsed_seconds": 0.0,
            "pixel_delta_magnitude": 0.0,
            "focus_transitions": 0,
            "input_mutations": 0,
        }
        payload.update(overrides)
        result = score_freshness_decay_stdlib(payload)
        assert result["ok"] is True
        assert result["decision"] == "evict_stale"
        assert expected_reason_part in result["reason"]

    def test_stale_epoch_evicts_with_zero_confidence(self) -> None:
        result = score_freshness_decay_stdlib(
            {
                "base_confidence": 0.99,
                "entry_epoch": 2,
                "current_epoch": 3,
            }
        )
        assert result["ok"] is True
        assert result["decision"] == "evict_stale"
        assert result["effective_confidence"] == 0.0
        assert result["reason"] == "stale_epoch"

    def test_future_epoch_rejected(self) -> None:
        result = score_freshness_decay_stdlib(
            {
                "base_confidence": 0.99,
                "entry_epoch": 5,
                "current_epoch": 3,
            }
        )
        assert result["ok"] is False
        assert "entry_epoch" in result["error"]

    @pytest.mark.parametrize(
        "payload",
        [
            {"base_confidence": True},
            {"base_confidence": math.nan},
            {"base_confidence": math.inf},
            {"base_confidence": -math.inf},
            {"base_confidence": 0.9, "half_life_seconds": 0.0},
            {"base_confidence": 0.9, "half_life_seconds": -5.0},
            {"base_confidence": 0.9, "fresh_threshold": 0.4, "verify_threshold": 0.7},
            {"base_confidence": 0.9, "elapsed_seconds": -1.0},
            {"base_confidence": 0.9, "pixel_decay_rate": -0.1},
            {"base_confidence": 0.9, "focus_decay_rate": -0.1},
            {"base_confidence": 0.9, "input_decay_rate": -0.1},
            {"base_confidence": 0.9, "focus_transitions": True},
            {"base_confidence": 0.9, "input_mutations": -1},
        ],
    )
    def test_invalid_inputs_return_ok_false(self, payload: dict[str, object]) -> None:
        result = score_freshness_decay_stdlib(payload)
        assert result["ok"] is False
        assert result["error"]

    def test_now_ts_before_cached_at_rejected(self) -> None:
        result = score_freshness_decay_stdlib(
            {
                "base_confidence": 0.95,
                "cached_at": 100.0,
                "now_ts": 99.0,
            }
        )
        assert result["ok"] is False
        assert "now_ts" in result["error"]

    def test_evaluate_entry_freshness_with_simple_namespaces(self) -> None:
        entry = SimpleNamespace(
            entry_id="e-1",
            label="submit_btn",
            base_confidence=0.95,
            source="jev",
            cached_at=10.0,
            epoch=2,
        )
        signals = SimpleNamespace(
            pixel_delta_magnitude=0.0,
            focus_transitions=0,
            input_mutations=0,
            elapsed_seconds=None,
        )
        policy = SimpleNamespace(
            half_life_seconds=30.0,
            pixel_decay_rate=2.0,
            focus_decay_rate=0.35,
            input_decay_rate=0.55,
            fresh_threshold=0.78,
            verify_threshold=0.42,
            pixel_evict_threshold=0.45,
            pixel_verify_threshold=0.02,
            focus_evict_threshold=3,
            input_evict_threshold=2,
            default_source_weight=0.80,
            source_weights={"jev": 1.0, "uia": 0.92, "som": 0.88},
            resolve_source_weight=lambda src: 1.0 if src == "jev" else 0.80,
        )

        fresh_res = evaluate_entry_freshness(
            entry,
            signals,
            policy=policy,
            now_ts=10.0,
            current_epoch=2,
            prefer_native=False,
        )
        assert fresh_res["ok"] is True
        assert fresh_res["backend"] == "python_stdlib_fallback"
        assert fresh_res["decision"] == "hit_fresh"
        assert fresh_res["reason"] == "fresh_and_stable"

        stale_res = evaluate_entry_freshness(
            entry,
            signals,
            policy=policy,
            now_ts=10.0,
            current_epoch=3,
            prefer_native=False,
        )
        assert stale_res["ok"] is True
        assert stale_res["decision"] == "evict_stale"
        assert stale_res["reason"] == "stale_epoch"
        assert stale_res["effective_confidence"] == 0.0

    def test_score_freshness_decay_prefer_native_false(self) -> None:
        result = score_freshness_decay(
            {"base_confidence": 0.95, "elapsed_seconds": 0.0},
            prefer_native=False,
        )
        assert result["ok"] is True
        assert result["backend"] == "python_stdlib_fallback"
        assert result["decision"] == "hit_fresh"


class TestReadShareMetricsBridge:
    """Tests for fractalpus.world_fabric.native_read_share_metrics_bridge."""

    def test_normal_cross_agent_reuse_metrics(self) -> None:
        result = score_read_share_metrics_stdlib(
            {
                "total_lookups": 100,
                "hits": 80,
                "stale_read_faults": 0,
                "cross_agent_reuse_hits": 60,
                "solo_hits": 20,
                "unique_keys": 20,
                "total_latency_ms": 200.0,
                "total_cold_latency_ms": 1000.0,
                "total_cost_usd": 0.25,
                "total_cold_cost_usd": 1.00,
                "bytes_served": 4000,
                "cold_baseline_bytes": 10000,
            }
        )
        assert result["ok"] is True
        assert result["backend"] == "python_stdlib_fallback"
        assert result["valid_hits"] == 80
        assert result["hit_rate_n"] == pytest.approx(0.8)
        assert result["hit_rate_1"] == pytest.approx(0.2)
        assert result["read_share_lift"] == pytest.approx(0.6)
        assert result["cross_agent_reuse_ratio"] == pytest.approx(0.75)
        assert result["fan_out_multiplier"] == pytest.approx(4.0)
        assert result["fan_out_multiplier"] > 1.0
        assert result["read_share_lift"] > 0.0
        assert result["latency_reduction_pct"] == pytest.approx(80.0)
        assert result["cost_reduction_pct"] == pytest.approx(75.0)
        assert result["coherency_fault_rate"] == pytest.approx(0.0)
        assert result["coherency_verified"] is True
        assert result["bytes_saved"] == 6000

    def test_stale_read_faults_break_coherency(self) -> None:
        result = score_read_share_metrics_stdlib(
            {
                "total_lookups": 50,
                "hits": 40,
                "stale_read_faults": 4,
                "cross_agent_reuse_hits": 20,
                "solo_hits": 16,
                "unique_keys": 10,
            }
        )
        assert result["ok"] is True
        assert result["valid_hits"] == 36
        assert result["coherency_verified"] is False
        assert result["coherency_fault_rate"] == pytest.approx(0.1)
        assert result["coherency_fault_rate"] > 0.0

    def test_zero_denominators_return_safe_finite_defaults(self) -> None:
        result = score_read_share_metrics_stdlib(
            {
                "total_lookups": 0,
                "hits": 0,
                "stale_read_faults": 0,
                "cross_agent_reuse_hits": 0,
                "solo_hits": 0,
                "unique_keys": 0,
                "total_latency_ms": 0.0,
                "total_cold_latency_ms": 0.0,
                "total_cost_usd": 0.0,
                "total_cold_cost_usd": 0.0,
                "bytes_served": 0,
                "cold_baseline_bytes": 0,
            }
        )
        assert result["ok"] is True
        assert result["hit_rate_n"] == 0.0
        assert result["hit_rate_1"] == 0.0
        assert result["read_share_lift"] == 0.0
        assert result["cross_agent_reuse_ratio"] == 0.0
        assert result["fan_out_multiplier"] == 1.0
        assert result["latency_reduction_pct"] == 0.0
        assert result["cost_reduction_pct"] == 0.0
        assert result["coherency_fault_rate"] == 0.0
        assert result["coherency_verified"] is True
        assert result["bytes_saved"] == 0
        for key, value in result.items():
            if isinstance(value, float):
                assert math.isfinite(value), f"{key} was not finite: {value!r}"

    def test_score_ledger_summary_round_trip(self) -> None:
        summary = {
            "total_lookups": 40,
            "hits": 30,
            "stale_read_faults": 0,
            "cross_agent_reuse_hits": 20,
            "solo_hits": 10,
            "active_agents": 4,
            "unique_keys": 10,
            "total_latency_ms": 100.0,
            "total_cold_latency_ms": 400.0,
            "total_cost_usd": 0.10,
            "total_cold_cost_usd": 0.50,
            "bytes_served": 2000,
            "cold_baseline_bytes": 8000,
        }
        result = score_ledger_summary(summary, prefer_native=False)
        assert result["ok"] is True
        assert result["backend"] == "python_stdlib_fallback"
        assert result["valid_hits"] == 30
        assert result["fan_out_multiplier"] == pytest.approx(3.0)
        assert result["bytes_saved"] == 6000
        assert result["coherency_verified"] is True

    def test_score_read_share_metrics_prefer_native_false(self) -> None:
        result = score_read_share_metrics(
            {"total_lookups": 10, "hits": 5, "unique_keys": 5, "cross_agent_reuse_hits": 5},
            prefer_native=False,
        )
        assert result["ok"] is True
        assert result["backend"] == "python_stdlib_fallback"
        assert result["fan_out_multiplier"] == pytest.approx(2.0)
