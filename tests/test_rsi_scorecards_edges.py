"""Behavioral edge-case tests for compounding_scorecard and wave_scorecard."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.rsi.compounding_scorecard import (
    CycleMetricsSnapshot,
    _compute_routing_ledger_samples,
    _compute_zero_rot,
    _extract_organ_counts,
    _normalize_reuse_savings,
    evaluate_regression_watchdog,
    record_cycle_snapshot,
)
from fractalpus.rsi.wave_scorecard import (
    _append_jsonl_atomic,
    _as_float,
    _as_int,
    _atomic_write_json,
    _compute_host_upgrade_lag_kpi,
    _compute_pass1_astra_kpi,
    _compute_zero_dollar_smartscript_kpi,
    format_scorecard_banner,
)


def test_normalize_reuse_savings_rejects_invalid_and_negative() -> None:
    assert _normalize_reuse_savings(None) == {}
    assert _normalize_reuse_savings(True) == {}
    assert _normalize_reuse_savings(float("nan")) == {}
    assert _normalize_reuse_savings(float("inf")) == {}
    assert _normalize_reuse_savings(-500) == {}
    assert _normalize_reuse_savings({"tokens_saved": -10, "usd_saved": -1.5}) == {}
    assert _normalize_reuse_savings(
        {"tokens_saved": float("nan"), "reuse_hits": float("inf"), "wall_ms_saved": True}
    ) == {}

    valid = _normalize_reuse_savings({"tokens_saved": 120.0, "usd_saved": -2.0, "reuse_hits": 3})
    assert valid == {
        "tokens_saved": 120.0,
        "wall_ms_saved": 0.0,
        "usd_saved": 0.0,
        "reuse_hits": 3.0,
    }


def test_cycle_snapshot_rejects_poisoned_values_and_clamps_ratio() -> None:
    snap = CycleMetricsSnapshot.from_mapping(
        {
            "cycle_id": "c1",
            "scar_to_gate_turnaround_s": -5.0,
            "release_latency_s": -12.0,
            "capability_effectiveness_ratio": 99.0,
            "smartscript_reuse_savings": {"tokens_saved": -100},
        }
    )
    assert snap.scar_to_gate_turnaround_s is None
    assert snap.release_latency_s is None
    assert snap.capability_effectiveness_ratio is None
    assert snap.smartscript_reuse_savings == {}

    clamped = CycleMetricsSnapshot.from_mapping(
        {"cycle_id": "c2", "invoked": 4, "effective": 10}
    )
    assert clamped.capability_effectiveness_ratio == 1.0

    neg_eff = CycleMetricsSnapshot.from_mapping(
        {"cycle_id": "c3", "invoked": 4, "effective": -1}
    )
    assert neg_eff.capability_effectiveness_ratio is None


def test_extract_organ_counts_clamps_and_rejects_bool_nan() -> None:
    assert _extract_organ_counts({"active_count": 10, "total_count": 5}) == (5, 5)
    assert _extract_organ_counts({"active_count": True, "total_count": 5}) == (0, 0)
    assert _extract_organ_counts({"active_count": float("nan"), "total_count": 5}) == (0, 0)
    assert _extract_organ_counts({"active_count": -1, "total_count": 5}) == (0, 0)


def test_zero_rot_ignores_negative_ttl(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(hours=1)).isoformat()
    (ops / "degraded_organs.jsonl").write_text(
        json.dumps({"organ": "alpha", "ts": recent, "ttl_seconds": -3600}) + "\n",
        encoding="utf-8",
    )
    res = _compute_zero_rot(tmp_path, now, tail_bytes=65536)
    assert res["zero_rot"] is False
    assert res["active_count"] == 1
    assert res["active_organs"] == ["alpha"]


def test_routing_ledger_ignores_out_of_range_score_and_negative_latency(tmp_path: Path) -> None:
    records = [
        {"score": 5.0, "latency_ms": -10.0},
        {"score": -0.5, "latency_ms": -1.0},
        {"score": 0.5, "latency_ms": 100.0},
        {"score": 0.9, "latency_ms": 80.0},
    ]
    res = _compute_routing_ledger_samples(tmp_path, records)
    assert res["early_window_accuracy"] is None
    assert res["early_window_latency_ms"] is None
    assert res["recent_window_accuracy"] == pytest.approx(0.7)
    assert res["recent_window_latency_ms"] == pytest.approx(90.0)


def test_watchdog_guards_invalid_min_consecutive_cycles() -> None:
    cycles = [
        {"cycle_id": "c1", "release_latency_s": 10.0},
        {"cycle_id": "c2", "release_latency_s": 20.0},
    ]
    res_zero = evaluate_regression_watchdog(cycles, min_consecutive_cycles=0)
    assert res_zero["min_consecutive_cycles"] == 1
    assert res_zero["status"] == "regression_detected"

    res_bool = evaluate_regression_watchdog(cycles, min_consecutive_cycles=False)
    assert res_bool["min_consecutive_cycles"] == 1


def test_record_cycle_snapshot_refuses_nan(tmp_path: Path) -> None:
    snap = CycleMetricsSnapshot(cycle_id="bad", release_latency_s=math.nan)
    with pytest.raises(ValueError):
        record_cycle_snapshot(tmp_path, snap)


def test_wave_scorecard_numeric_and_banner_guards() -> None:
    assert _as_int(True, None) is None
    assert _as_int(False, None) is None
    assert _as_int(float("nan"), None) is None
    assert _as_int(float("inf"), None) is None
    assert _as_float(True, None) is None
    assert _as_float(float("nan"), None) is None
    assert _as_float(float("-inf"), None) is None

    assert format_scorecard_banner({"wave_id": "w1"}, max_chars=0) == ""
    assert format_scorecard_banner({"wave_id": "w1"}, max_chars=-1) == ""
    assert format_scorecard_banner({"wave_id": "w1"}, max_chars=True) == ""
    assert format_scorecard_banner({"wave_id": "w1"}, max_chars=False) == ""


def test_wave_scorecard_atomic_writers_refuse_nan(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _atomic_write_json(tmp_path / "bad.json", {"x": math.nan})
    with pytest.raises(ValueError):
        _append_jsonl_atomic(tmp_path / "bad.jsonl", {"x": math.inf})


def test_wave_scorecard_anti_theater_kpi_edges() -> None:
    pass1 = _compute_pass1_astra_kpi(
        [
            {"pr_number": 1, "pass_index": 1, "verdict": "FAIL", "sha": "a", "initial_pr_sha": "a"},
            {"pr_number": 1, "pass_index": 2, "verdict": "PASS", "sha": "b", "initial_pr_sha": "a"},
            {"pr_number": 2, "pass_index": 1, "verdict": "PASS", "sha": "", "initial_pr_sha": ""},
            {"pr_number": 3, "pass_index": 1, "verdict": "PASS", "sha": "c", "initial_pr_sha": "c", "dry_run": True},
        ]
    )
    assert pass1["pass1_astra_total"] == 2
    assert pass1["pass1_astra_passed"] == 0
    assert pass1["pass1_astra_pass_rate"] == 0.0

    lag = _compute_host_upgrade_lag_kpi(
        [
            {"canary_5of5_ok": False, "lag_min": 1.0},
            {"canary_5of5_ok": True, "lag_min": -5.0},
            {"canary_5of5_ok": True, "lag_min": math.nan},
            {"canary_5of5_ok": True, "lag_min": 4.5},
        ]
    )
    assert lag["verified_host_upgrades_count"] == 1
    assert lag["host_self_upgrade_lag_min"] == 4.5

    zero = _compute_zero_dollar_smartscript_kpi(
        [
            {"execution_mode": "native_blood", "success": True, "non_noop": True},
            {"execution_mode": "system1", "success": True, "non_noop": False},
            {"execution_mode": "system1", "success": True, "dry_run": True},
            {"execution_mode": "system1", "success": False},
        ]
    )
    assert zero["total_mechanical_ops_count"] == 3
    assert zero["zero_dollar_ops_count"] == 1
    assert zero["zero_dollar_smartscript_share"] == pytest.approx(round(1 / 3, 4))
