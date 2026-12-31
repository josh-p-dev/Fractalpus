"""Behavioral tests for read_share_metrics and compounding_scorecard."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.telemetry.compounding_scorecard import (
    _collect_velocity_metrics,
    _compute_before_after,
    _extract_float,
    _parse_iso_timestamp,
    build_compounding_blood_digest,
    collect_compounding_scorecard,
)
from fractalpus.world_fabric.read_share_metrics import (
    ReadShareLedger,
    _compute_witness_sha256,
    verify_witness_receipt,
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. fractalpus.world_fabric.read_share_metrics
# ---------------------------------------------------------------------------


class TestReadShareMetrics:
    def test_empty_ledger_zero_denominator_handling(self) -> None:
        ledger = ReadShareLedger()
        summary = ledger.summarize_scaling()

        assert summary.total_lookups == 0
        assert summary.hits == 0
        assert summary.misses == 0
        assert summary.write_backs == 0
        assert summary.stale_read_faults == 0
        assert summary.cross_agent_reuse_hits == 0
        assert summary.active_agents == 0
        assert summary.unique_keys == 0
        assert summary.hit_rate_n == 0.0
        assert summary.hit_rate_1 == 0.0
        assert summary.read_share_lift == 0.0
        assert summary.cross_agent_reuse_ratio == 0.0
        assert summary.latency_reduction_pct == 0.0
        assert summary.cost_reduction_pct == 0.0
        assert summary.coherency_fault_rate == 0.0
        assert summary.coherency_verified is True
        assert summary.bytes_saved == 0
        assert all(
            math.isfinite(val)
            for val in (
                summary.hit_rate_n,
                summary.hit_rate_1,
                summary.read_share_lift,
                summary.cross_agent_reuse_ratio,
                summary.latency_reduction_pct,
                summary.cost_reduction_pct,
                summary.coherency_fault_rate,
            )
        )

    def test_valid_multi_agent_read_share_accounting_and_witness(self) -> None:
        ledger = ReadShareLedger()

        # Agent A misses and writes back key k1
        r1 = ledger.record_lookup(
            "agent-a",
            "k1",
            hit=False,
            write_back=True,
            latency_ms=100.0,
            cost_usd=0.10,
            cold_baseline_latency_ms=100.0,
            cold_baseline_cost_usd=0.10,
            entry_version=1,
            current_version=1,
            bytes_served=1000,
            cold_baseline_bytes=1000,
        )
        assert r1.hit is False
        assert r1.write_back is True
        assert r1.cross_agent_reuse is False
        assert r1.stale_read_fault is False

        # Agent B hits k1 (cross-agent reuse)
        r2 = ledger.record_lookup(
            "agent-b",
            "k1",
            hit=True,
            latency_ms=10.0,
            cost_usd=0.01,
            cold_baseline_latency_ms=100.0,
            cold_baseline_cost_usd=0.10,
            entry_version=1,
            current_version=1,
            bytes_served=200,
            cold_baseline_bytes=1000,
        )
        assert r2.hit is True
        assert r2.cross_agent_reuse is True
        assert r2.populator_agent_id == "agent-a"

        # Agent A hits k1 again (solo hit)
        r3 = ledger.record_lookup(
            "agent-a",
            "k1",
            hit=True,
            latency_ms=10.0,
            cost_usd=0.01,
            cold_baseline_latency_ms=100.0,
            cold_baseline_cost_usd=0.10,
            entry_version=1,
            current_version=1,
            bytes_served=200,
            cold_baseline_bytes=1000,
        )
        assert r3.hit is True
        assert r3.cross_agent_reuse is False

        summary = ledger.summarize_scaling()
        assert summary.total_lookups == 3
        assert summary.hits == 2
        assert summary.misses == 1
        assert summary.write_backs == 1
        assert summary.cross_agent_reuse_hits == 1
        assert summary.active_agents == 2
        assert summary.unique_keys == 1
        assert summary.hit_rate_n == pytest.approx(2 / 3)
        assert summary.hit_rate_1 == pytest.approx(1 / 3)
        assert summary.read_share_lift == pytest.approx(1 / 3)
        assert summary.cross_agent_reuse_ratio == pytest.approx(0.5)
        assert summary.latency_reduction_pct == pytest.approx((300.0 - 120.0) / 300.0 * 100.0)
        assert summary.cost_reduction_pct == pytest.approx((0.30 - 0.12) / 0.30 * 100.0)
        assert summary.bytes_saved == 3000 - 1400
        assert summary.coherency_verified is True

        receipt = ledger.to_witness_receipt()
        assert verify_witness_receipt(receipt) is True

        tampered = dict(receipt)
        tampered["coherency_verified"] = False
        assert verify_witness_receipt(tampered) is False

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"latency_ms": -0.1},
            {"latency_ms": 1.0, "cost_usd": -0.01},
            {"latency_ms": 1.0, "cold_baseline_latency_ms": -1.0},
            {"latency_ms": 1.0, "cold_baseline_cost_usd": -0.5},
            {"latency_ms": 1.0, "bytes_served": -1},
            {"latency_ms": 1.0, "cold_baseline_bytes": -5},
            {"latency_ms": 1.0, "entry_version": -1},
            {"latency_ms": 1.0, "current_version": -2},
        ],
    )
    def test_negative_values_raise_value_error(self, kwargs: dict[str, Any]) -> None:
        ledger = ReadShareLedger()
        with pytest.raises(ValueError):
            ledger.record_lookup("agent-a", "k1", hit=True, **kwargs)
        assert ledger.summarize_scaling().total_lookups == 0

    @pytest.mark.parametrize(
        "bad_float",
        [float("nan"), float("inf"), float("-inf")],
    )
    @pytest.mark.parametrize(
        "field",
        ["latency_ms", "cost_usd", "cold_baseline_latency_ms", "cold_baseline_cost_usd"],
    )
    def test_non_finite_floats_raise_value_error(
        self, field: str, bad_float: float
    ) -> None:
        ledger = ReadShareLedger()
        kwargs: dict[str, Any] = {"latency_ms": 1.0}
        kwargs[field] = bad_float
        with pytest.raises(ValueError):
            ledger.record_lookup("agent-a", "k1", hit=True, **kwargs)
        assert ledger.summarize_scaling().total_lookups == 0

    @pytest.mark.parametrize(
        "field",
        [
            "latency_ms",
            "cost_usd",
            "cold_baseline_latency_ms",
            "cold_baseline_cost_usd",
            "bytes_served",
            "cold_baseline_bytes",
            "entry_version",
            "current_version",
        ],
    )
    def test_bool_values_raise_type_error(self, field: str) -> None:
        ledger = ReadShareLedger()
        kwargs: dict[str, Any] = {"latency_ms": 1.0}
        kwargs[field] = True
        with pytest.raises(TypeError):
            ledger.record_lookup("agent-a", "k1", hit=True, **kwargs)
        assert ledger.summarize_scaling().total_lookups == 0

    def test_accumulator_overflow_raises_and_leaves_state_unchanged(self) -> None:
        ledger = ReadShareLedger()
        ledger.record_lookup("agent-a", "k1", hit=False, latency_ms=1e308)
        with pytest.raises(ValueError, match="overflowed"):
            ledger.record_lookup("agent-a", "k2", hit=False, latency_ms=1e308)

        summary = ledger.summarize_scaling()
        assert summary.total_lookups == 1
        assert summary.misses == 1
        assert summary.unique_keys == 1

    def test_future_version_drift_raises_and_leaves_state_unchanged(self) -> None:
        ledger = ReadShareLedger()
        with pytest.raises(ValueError, match="version drift"):
            ledger.record_lookup(
                "agent-a",
                "k1",
                hit=True,
                latency_ms=5.0,
                entry_version=3,
                current_version=2,
            )
        summary = ledger.summarize_scaling()
        assert summary.total_lookups == 0
        assert summary.hits == 0

    def test_stale_read_fault_recorded_and_excluded_from_hit_rate_n(self) -> None:
        ledger = ReadShareLedger()
        receipt = ledger.record_lookup(
            "agent-a",
            "k1",
            hit=True,
            latency_ms=5.0,
            entry_version=1,
            current_version=2,
        )
        assert receipt.stale_read_fault is True

        summary = ledger.summarize_scaling()
        assert summary.total_lookups == 1
        assert summary.hits == 1
        assert summary.stale_read_faults == 1
        assert summary.coherency_fault_rate == pytest.approx(1.0)
        assert summary.coherency_verified is False
        assert summary.hit_rate_n == 0.0

    @pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
    def test_compute_witness_sha256_rejects_non_finite_floats(
        self, bad_val: float
    ) -> None:
        with pytest.raises(ValueError):
            _compute_witness_sha256({"metric": bad_val})

    def test_ratios_remain_bounded(self) -> None:
        ledger = ReadShareLedger()
        ledger.record_lookup("a", "k1", hit=False, write_back=True, latency_ms=50.0)
        ledger.record_lookup("b", "k1", hit=True, latency_ms=5.0)
        ledger.record_lookup(
            "c", "k1", hit=True, latency_ms=5.0, entry_version=1, current_version=2
        )
        summary = ledger.summarize_scaling()
        assert 0.0 <= summary.hit_rate_n <= 1.0
        assert 0.0 <= summary.hit_rate_1 <= 1.0
        assert 0.0 <= summary.cross_agent_reuse_ratio <= 1.0
        assert 0.0 <= summary.coherency_fault_rate <= 1.0
        assert -1.0 <= summary.read_share_lift <= 1.0


# ---------------------------------------------------------------------------
# 2. fractalpus.telemetry.compounding_scorecard
# ---------------------------------------------------------------------------


class TestCompoundingScorecard:
    @pytest.mark.parametrize(
        "bad_val",
        [float("nan"), float("inf"), float("-inf"), True, False, "12.5", None],
    )
    def test_extract_float_rejects_invalid_values(self, bad_val: Any) -> None:
        assert _extract_float({"x": bad_val}, ("x",)) is None

    @pytest.mark.parametrize(
        "bad_ts",
        [float("nan"), float("inf"), float("-inf"), -1.0, -0.001, True, ""],
    )
    def test_parse_iso_timestamp_rejects_invalid_values(self, bad_ts: Any) -> None:
        assert _parse_iso_timestamp(bad_ts) is None

    def test_compute_before_after_ignores_non_finite_values(self) -> None:
        assert _compute_before_after([float("nan"), float("inf"), float("-inf")]) == (
            None,
            None,
            None,
        )
        assert _compute_before_after([float("nan"), 10.0, float("inf"), 25.0]) == (
            10.0,
            25.0,
            15.0,
        )

    def test_smartscript_hit_rate_filters_invalid_samples(self, tmp_path: Path) -> None:
        ss_dir = tmp_path / ".ops" / "smartscripts"
        _write_json(
            ss_dir / "batch.json",
            [
                {"hit_rate_pct": -5.0},
                {"hit_rate_pct": 120.0},
                {"hits": -1, "total": 10},
                {"hits": 5, "total": -10},
                {"hits": 12, "total": 10},
                {"hit_rate_pct": 40.0},
                {"hits": 8, "total": 10},
            ],
        )
        report = collect_compounding_scorecard(tmp_path)
        metric = report["metrics"]["smartscript_hit_rate"]
        assert metric["evidence_level"] == "live_verified"
        assert metric["samples"] == 2
        assert metric["before"] == 40.0
        assert metric["after"] == 80.0
        assert metric["delta"] == 40.0

    def test_four_system_cost_roi_ignores_negative_bool_and_non_finite_counts(
        self, tmp_path: Path
    ) -> None:
        cost_dir = tmp_path / ".ops" / "cost"
        _write_json(
            cost_dir / "roi.json",
            [
                {"s0_blood": -3, "s1_jev": True, "s2_embedded": float("nan"), "s2_swarm": float("inf")},
                {"s0_blood": 4, "s1_jev": 2, "s2_embedded": 1, "s2_swarm": 0},
            ],
        )
        report = collect_compounding_scorecard(tmp_path)
        breakdown = report["metrics"]["four_system_cost_roi"]["breakdown"]
        assert breakdown == {"s0_blood": 4, "s1_jev": 2, "s2_embedded": 1, "s2_swarm": 0}

    def test_worktree_hygiene_and_organ_activations_ignore_negative_counts(
        self, tmp_path: Path
    ) -> None:
        # Create minimal git worktrees directory so worktree_hygiene inspects it
        git_dir = tmp_path / ".git"
        wt_entry = git_dir / "worktrees" / "wt1"
        wt_entry.mkdir(parents=True)
        (wt_entry / "gitdir").write_text(str(tmp_path / "missing-wt"), encoding="utf-8")

        _write_json(
            tmp_path / ".ops" / "telemetry" / "wt.json",
            [{"stale_worktrees": -5}, {"stale_worktrees": 3}],
        )
        _write_json(
            tmp_path / ".ops" / "organ_activations" / "organs.json",
            [{"activated_count": -2}, {"activated_count": 7}],
        )

        report = collect_compounding_scorecard(tmp_path)
        wt_metric = report["metrics"]["worktree_hygiene"]
        assert wt_metric["before"] == 3
        assert wt_metric["stale"] == 1

        org_metric = report["metrics"]["organ_activations"]
        assert org_metric["samples"] == 1
        assert org_metric["current"] == 7

    def test_live_desktop_proof_pass_rate_ignores_out_of_range(
        self, tmp_path: Path
    ) -> None:
        _write_json(
            tmp_path / ".ops" / "desktop_proofs" / "proofs.json",
            [
                {"pass_rate_pct": -10.0},
                {"pass_rate_pct": 105.0},
                {"pass_rate_pct": 75.0},
            ],
        )
        report = collect_compounding_scorecard(tmp_path)
        metric = report["metrics"]["live_desktop_proof_pass_rate"]
        assert metric["evidence_level"] == "live_verified"
        assert metric["samples"] == 1
        assert metric["current"] == 75.0

    @pytest.mark.parametrize("window_hours", [0, -4.5])
    def test_velocity_metrics_zero_or_negative_window_returns_none_rates(
        self, tmp_path: Path, window_hours: float
    ) -> None:
        ops_dir = tmp_path / ".ops"
        _write_json(
            ops_dir / "velocity" / "v.json",
            {"prs_merged": 10, "scars_cured": 4, "window_hours": window_hours},
        )
        velocity, missing = _collect_velocity_metrics(
            ops_dir, {"latest": "v1.0.0", "previous": "v0.9.0"}
        )
        assert velocity["prs_per_hour"] is None
        assert velocity["scar_cure_velocity_per_hour"] is None
        assert "velocity.window_hours" in missing

    def test_velocity_metrics_valid_window_computes_exact_rates(
        self, tmp_path: Path
    ) -> None:
        ops_dir = tmp_path / ".ops"
        _write_json(
            ops_dir / "velocity" / "v.json",
            {"prs_merged": 12, "scars_cured": 3, "window_hours": 6.0},
        )
        velocity, missing = _collect_velocity_metrics(
            ops_dir, {"latest": "v1.0.0", "previous": "v0.9.0"}
        )
        assert velocity["prs_per_hour"] == 2.0
        assert velocity["scar_cure_velocity_per_hour"] == 0.5
        assert velocity["data_status"] == "complete"
        assert missing == []

    def test_collect_compounding_scorecard_empty_repo_and_digest(
        self, tmp_path: Path
    ) -> None:
        report = collect_compounding_scorecard(tmp_path)
        counts = report["evidence_summary"]["counts"]
        assert math.isfinite(report["elapsed_ms"])
        assert counts["live_verified"] == 0
        assert counts["unit_verified"] == 0
        assert counts["unmeasured"] == 8
        for entry in report["metrics"].values():
            assert entry["evidence_level"] == "unmeasured"

        digest = build_compounding_blood_digest(tmp_path, scorecard=report)
        assert digest["data_status"] == "missing"
        assert digest["velocity"]["prs_per_hour"] is None
        assert digest["velocity"]["scar_cure_velocity_per_hour"] is None
