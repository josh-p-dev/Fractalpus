"""Behavioral contract tests for World-Fabric surface ID, share-hit, and tile-cohere bridges."""

from __future__ import annotations

import json
import math

import pytest

from fractalpus.world_fabric.native_share_hit_bridge import (
    score_ledger_summary,
    score_share_hit_stdlib,
)
from fractalpus.world_fabric.native_surface_id_bridge import (
    canonicalize,
    canonicalize_json,
    health,
)
from fractalpus.world_fabric.native_tile_cohere_bridge import check_tile_coherence


class TestSurfaceIdBridgeContracts:
    def test_health_reports_ok_and_safe_flags(self) -> None:
        receipt = health()
        assert receipt["ok"] is True
        assert receipt["package"] == "surface_id_s0"
        assert receipt["unsafe_used"] is False
        assert receipt["crypto_std_used"] is False

    def test_deterministic_hash_across_case_and_whitespace(self) -> None:
        a = canonicalize(
            {
                "surface_id": "  Main   Canvas  WINDOW ",
                "bounds": {"x1": 0, "y1": 0, "x2": 1920, "y2": 1080},
                "dirty_regions": [],
            }
        )
        b = canonicalize(
            {
                "surface_id": "main canvas window",
                "bounds": {"x1": 0.0, "y1": 0.0, "x2": 1920.0, "y2": 1080.0},
                "dirty_regions": [],
            }
        )
        assert a["ok"] is True and b["ok"] is True
        assert a["surface_id"] == "main canvas window"
        assert a["fingerprint"] == b["fingerprint"]

    def test_negative_zero_normalizes_to_same_fingerprint(self) -> None:
        pos = canonicalize(
            {
                "surface_id": "viewport-1",
                "bounds": {"x1": 0.0, "y1": 0.0, "x2": 800.0, "y2": 600.0},
            }
        )
        neg = canonicalize(
            {
                "surface_id": "viewport-1",
                "bounds": {"x1": -0.0, "y1": -0.0, "x2": 800.0, "y2": 600.0},
            }
        )
        assert pos["ok"] is True and neg["ok"] is True
        assert pos["fingerprint"] == neg["fingerprint"]

    def test_dirty_region_clamping_coalescing_order_independence(self) -> None:
        r1 = {"x1": 10, "y1": 10, "x2": 50, "y2": 50}
        r2 = {"x1": 50, "y1": 10, "x2": 100, "y2": 50}  # touches r1
        r3 = {"x1": 200, "y1": 200, "x2": 400, "y2": 400}  # clipped to 300x300
        bounds = {"x1": 0, "y1": 0, "x2": 300, "y2": 300}

        fwd = canonicalize(
            {"surface_id": "editor", "bounds": bounds, "dirty_regions": [r1, r2, r3]}
        )
        rev = canonicalize(
            {"surface_id": "editor", "bounds": bounds, "dirty_regions": [r3, r2, r1]}
        )
        assert fwd["ok"] is True and rev["ok"] is True
        assert fwd["fingerprint"] == rev["fingerprint"]
        assert fwd["dirty_regions"] == [
            {"x1": 10.0, "y1": 10.0, "x2": 100.0, "y2": 50.0},
            {"x1": 200.0, "y1": 200.0, "x2": 300.0, "y2": 300.0},
        ]

    @pytest.mark.parametrize(
        ("payload", "expected_error"),
        [
            ({"surface_id": "   ", "bounds": {"x1": 0, "y1": 0, "x2": 10, "y2": 10}}, "empty_surface_id"),
            ({"surface_id": "s1", "bounds": {"x1": -1, "y1": 0, "x2": 10, "y2": 10}}, "negative_coord"),
            ({"surface_id": "s1", "bounds": {"x1": 10, "y1": 0, "x2": 5, "y2": 10}}, "invalid_bounds"),
            ({"surface_id": "s1", "bounds": {"x1": 0, "y1": 0, "x2": math.inf, "y2": 10}}, "non_finite_numeric_field"),
            ({"surface_id": "s1", "bounds": {"x1": 0, "y1": 0, "x2": math.nan, "y2": 10}}, "non_finite_numeric_field"),
        ],
    )
    def test_rejects_invalid_inputs(self, payload: dict, expected_error: str) -> None:
        res = canonicalize(payload)
        assert res["ok"] is False
        assert res["error"] == expected_error

    def test_canonicalize_json_handles_malformed_and_valid_json(self) -> None:
        bad = canonicalize_json("{not json")
        assert bad["ok"] is False
        assert bad["error"] == "malformed_json"

        good = canonicalize_json(
            json.dumps(
                {
                    "surface_id": "HUD",
                    "bounds": {"x1": 0, "y1": 0, "x2": 100, "y2": 50},
                }
            )
        )
        assert good["ok"] is True
        assert good["surface_id"] == "hud"


class TestShareHitBridgeContracts:
    def test_superlinear_fan_out_and_read_share_lift(self) -> None:
        res = score_share_hit_stdlib(
            {
                "total_lookups": 100,
                "hits": 90,
                "stale_read_faults": 0,
                "cross_agent_reuse_hits": 60,
                "solo_hits": 30,
                "unique_keys": 20,
                "total_latency_ms": 200.0,
                "total_cold_latency_ms": 1000.0,
                "total_cost_usd": 0.25,
                "total_cold_cost_usd": 1.0,
                "bytes_served": 4000,
                "cold_baseline_bytes": 16000,
            }
        )
        assert res["ok"] is True
        assert res["valid_hits"] == 90
        assert res["hit_rate_n"] == pytest.approx(0.9)
        assert res["hit_rate_1"] == pytest.approx(0.3)
        assert res["read_share_lift"] == pytest.approx(0.6)
        assert res["cross_agent_reuse_ratio"] == pytest.approx(60.0 / 90.0)
        assert res["fan_out_multiplier"] == pytest.approx(4.0)
        assert res["latency_reduction_pct"] == pytest.approx(80.0)
        assert res["cost_reduction_pct"] == pytest.approx(75.0)
        assert res["bytes_saved"] == 12000
        assert res["coherency_verified"] is True
        assert res["coherency_fault_rate"] == 0.0

    def test_zero_denominators_do_not_raise(self) -> None:
        res = score_share_hit_stdlib({})
        assert res["ok"] is True
        assert res["hit_rate_n"] == 0.0
        assert res["fan_out_multiplier"] == 1.0
        assert res["latency_reduction_pct"] == 0.0
        assert res["cost_reduction_pct"] == 0.0
        assert res["bytes_saved"] == 0
        assert res["coherency_verified"] is True

    def test_negative_telemetry_is_clamped(self) -> None:
        res = score_share_hit_stdlib(
            {
                "total_latency_ms": -50.0,
                "total_cold_latency_ms": 100.0,
                "total_cost_usd": -1.0,
                "total_cold_cost_usd": 10.0,
                "bytes_served": -500,
                "cold_baseline_bytes": 1000,
            }
        )
        assert res["latency_reduction_pct"] == pytest.approx(100.0)
        assert res["cost_reduction_pct"] == pytest.approx(100.0)
        assert res["bytes_saved"] == 1000

    def test_stale_faults_fail_coherency_verification(self) -> None:
        res = score_ledger_summary(
            {"total_lookups": 10, "hits": 10, "stale_read_faults": 2},
            prefer_native=False,
        )
        assert res["valid_hits"] == 8
        assert res["coherency_verified"] is False
        assert res["coherency_fault_rate"] == pytest.approx(0.2)


class TestTileCohereBridgeContracts:
    def test_coherent_tiles_pass(self) -> None:
        res = check_tile_coherence(
            current_epoch=5,
            previous_epoch=4,
            tiles=[
                {"tile_key": "t0", "tile_epoch": 5, "digest": "abc"},
                {"tile_key": "t1", "tile_epoch": 5, "digest": "def"},
            ],
            prefer_blood=False,
        )
        assert res["ok"] is True
        assert res["coherent"] is True
        assert res["verdict"] == "coherent"
        assert res["coherent_tiles"] == ["t0", "t1"]
        assert res["invalid_count"] == 0

    def test_epoch_regression_and_tile_reasons(self) -> None:
        reg = check_tile_coherence(
            current_epoch=3,
            previous_epoch=5,
            tiles=[{"tile_key": "t0", "tile_epoch": 3, "digest": "ok"}],
            prefer_blood=False,
        )
        assert reg["coherent"] is False
        assert reg["epoch_monotonic"] is False
        assert reg["verdict"] == "epoch_regression"

        mixed = check_tile_coherence(
            current_epoch=5,
            previous_epoch=5,
            tiles=[
                {"tile_key": "stale", "tile_epoch": 4, "digest": "a"},
                {"tile_key": "future", "tile_epoch": 6, "digest": "b"},
                {"tile_key": "empty", "tile_epoch": 5, "digest": ""},
                {"tile_key": "good", "tile_epoch": 5, "digest": "c"},
            ],
            prefer_blood=False,
        )
        assert mixed["coherent"] is False
        assert mixed["verdict"] == "stale_tiles"
        assert mixed["coherent_tiles"] == ["good"]
        reasons = {entry["tile_key"]: entry["reason"] for entry in mixed["stale_tiles"]}
        assert reasons == {
            "stale": "stale_epoch",
            "future": "future_epoch",
            "empty": "missing_digest",
        }

    def test_geometry_resize_invalidates_tiles(self) -> None:
        res = check_tile_coherence(
            current_epoch=7,
            previous_epoch=6,
            tiles=[
                {
                    "tile_key": "resized",
                    "tile_epoch": 7,
                    "digest": "aaa",
                    "bounds": {"x1": 0, "y1": 0, "x2": 1280, "y2": 720},
                },
                {
                    "tile_key": "matching",
                    "tile_epoch": 7,
                    "digest": "bbb",
                    "bounds": {"x1": -0.0, "y1": 0.0, "x2": 1920, "y2": 1080},
                },
            ],
            expected_bounds={"x1": 0, "y1": 0, "x2": 1920, "y2": 1080},
        )
        assert res["ok"] is True
        assert res["coherent"] is False
        assert res["verdict"] == "geometry_resized"
        assert res["coherent_tiles"] == ["matching"]
        assert res["stale_tiles"] == [
            {"tile_key": "resized", "tile_epoch": 7, "reason": "geometry_resized"}
        ]

    @pytest.mark.parametrize(
        ("current", "prev", "tiles"),
        [
            (True, 0, []),
            (0, False, []),
            (1, 0, "not-a-sequence"),
            (1, 0, [123]),
            (1, 0, [{"tile_key": "x", "tile_epoch": True, "digest": "a"}]),
        ],
    )
    def test_invalid_inputs_return_error(self, current: object, prev: object, tiles: object) -> None:
        res = check_tile_coherence(current, prev, tiles, prefer_blood=False)  # type: ignore[arg-type]
        assert res["ok"] is False
        assert "INVALID_INPUT" in res["error"]
