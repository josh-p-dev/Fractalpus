"""Behavioral tests for ASI-F2 (#5612) Longitudinal RSI Compounding Scorecard & Watchdog."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.rsi.compounding_scorecard import (
    CycleMetricsSnapshot,
    LongitudinalScorecard,
    MetricTrend,
    RegressionAlert,
    compute_compounding_scorecard,
    compute_longitudinal_scorecard,
    evaluate_regression_watchdog,
    format_compounding_scorecard,
    format_longitudinal_scorecard,
    load_rsi_cycle_snapshots,
    record_cycle_snapshot,
)


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(rec) for rec in records) + "\n"
    path.write_bytes(text.encode("utf-8"))


# ---------------------------------------------------------------------------
# 1. Empty / missing .ops/ repo
# ---------------------------------------------------------------------------


def test_empty_repo_returns_empty_snapshots_and_insufficient_data(tmp_path: Path) -> None:
    repo = tmp_path / "empty_repo"
    repo.mkdir()

    assert load_rsi_cycle_snapshots(repo) == []

    scorecard = compute_longitudinal_scorecard(repo)
    assert scorecard["cycle_count"] == 0
    assert scorecard["cycles"] == []
    assert scorecard["overall_direction"] == "insufficient_data"
    assert scorecard["watchdog"]["status"] == "insufficient_data"
    assert scorecard["watchdog"]["alert_count"] == 0
    assert scorecard["watchdog"]["pendulum_count"] == 0

    rendered = format_longitudinal_scorecard(scorecard)
    assert "[unmeasured]" not in rendered
    assert "insufficient_data" in rendered

    comp = compute_compounding_scorecard(repo)
    comp_rendered = format_compounding_scorecard(comp)
    assert "[unmeasured]" not in comp_rendered


def test_missing_repo_path_handled_truthfully(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"

    assert load_rsi_cycle_snapshots(missing) == []
    scorecard = compute_longitudinal_scorecard(missing)
    assert scorecard["cycle_count"] == 0
    assert scorecard["overall_direction"] == "insufficient_data"
    assert scorecard["watchdog"]["status"] == "insufficient_data"
    assert scorecard["watchdog"]["alert_count"] == 0


# ---------------------------------------------------------------------------
# 2. record_cycle_snapshot + load_rsi_cycle_snapshots roundtrip
# ---------------------------------------------------------------------------


def test_record_and_load_cycle_snapshots_roundtrip(tmp_path: Path) -> None:
    repo = tmp_path / "roundtrip_repo"
    snap1 = CycleMetricsSnapshot(
        cycle_id="cycle-001",
        timestamp_utc="2026-12-01T00:00:00Z",
        scar_to_gate_turnaround_s=120.0,
        capability_effectiveness_ratio=0.55,
        release_latency_s=300.0,
        smartscript_reuse_savings={
            "tokens_saved": 1000.0,
            "wall_ms_saved": 500.0,
            "usd_saved": 0.25,
            "reuse_hits": 2.0,
        },
        repo_id="fractalpus",
        source_paths=[".ops/rsi_cycles.jsonl"],
        metadata={"wave": "w1"},
    )
    snap2_dict = {
        "cycle_id": "cycle-002",
        "timestamp_utc": "2026-12-02T00:00:00Z",
        "scar_to_gate_turnaround_s": 85.0,
        "capability_effectiveness_ratio": 0.72,
        "release_latency_s": 210.0,
        "smartscript_reuse_savings": {
            "tokens_saved": 2500.0,
            "wall_ms_saved": 1200.0,
            "usd_saved": 0.60,
            "reuse_hits": 5.0,
        },
        "repo_id": "fractalpus",
        "metadata": {"wave": "w2"},
    }

    ledger_path = record_cycle_snapshot(repo, snap1)
    assert ledger_path == repo / ".ops" / "rsi_cycles.jsonl"
    assert ledger_path.is_file()

    ledger_path_2 = record_cycle_snapshot(repo, snap2_dict)
    assert ledger_path_2 == ledger_path

    raw_bytes = ledger_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "Ledger must be BOM-less UTF-8"
    assert b"\r\n" not in raw_bytes, "Ledger must use LF (\\n) line endings"
    raw_lines = raw_bytes.decode("utf-8").splitlines()
    assert len(raw_lines) == 2

    loaded = load_rsi_cycle_snapshots(repo)
    assert len(loaded) == 2
    assert isinstance(loaded[0], CycleMetricsSnapshot)
    assert isinstance(loaded[1], CycleMetricsSnapshot)
    assert [s.cycle_id for s in loaded] == ["cycle-001", "cycle-002"]

    assert loaded[0].scar_to_gate_turnaround_s == pytest.approx(120.0)
    assert loaded[0].capability_effectiveness_ratio == pytest.approx(0.55)
    assert loaded[0].release_latency_s == pytest.approx(300.0)
    assert loaded[0].smartscript_reuse_savings["tokens_saved"] == pytest.approx(1000.0)
    assert loaded[0].smartscript_reuse_savings["wall_ms_saved"] == pytest.approx(500.0)
    assert loaded[0].smartscript_reuse_savings["usd_saved"] == pytest.approx(0.25)
    assert loaded[0].smartscript_reuse_savings["reuse_hits"] == pytest.approx(2.0)

    assert loaded[1].scar_to_gate_turnaround_s == pytest.approx(85.0)
    assert loaded[1].capability_effectiveness_ratio == pytest.approx(0.72)
    assert loaded[1].release_latency_s == pytest.approx(210.0)
    assert loaded[1].smartscript_reuse_savings["tokens_saved"] == pytest.approx(2500.0)

    d = loaded[0].to_dict()
    assert d["cycle_id"] == "cycle-001"
    rebuilt = CycleMetricsSnapshot.from_mapping(d)
    assert rebuilt.cycle_id == "cycle-001"
    assert rebuilt.scar_to_gate_turnaround_s == pytest.approx(120.0)


def test_from_mapping_accepts_aliases_and_scalar_reuse_savings() -> None:
    snap = CycleMetricsSnapshot.from_mapping(
        {
            "wave": "wave-7",
            "ts": "2026-12-05T12:00:00Z",
            "invoked": 10,
            "effective": 8,
            "smartscript_reuse_savings": 1500.0,
        }
    )
    assert snap.cycle_id == "wave-7"
    assert snap.timestamp_utc == "2026-12-05T12:00:00Z"
    assert snap.capability_effectiveness_ratio == pytest.approx(0.8)
    assert snap.smartscript_reuse_savings["tokens_saved"] == pytest.approx(1500.0)


# ---------------------------------------------------------------------------
# 3. Multi-ledger .ops/ ingestion
# ---------------------------------------------------------------------------


def test_multi_ledger_ops_ingestion_and_enrichment(tmp_path: Path) -> None:
    repo = tmp_path / "multi_ledger_repo"
    ops = repo / ".ops"

    _write_jsonl(
        ops / "rsi_events.jsonl",
        [
            {
                "cycle_id": "c1",
                "utc": "2026-12-01T10:00:00Z",
                "scar_to_gate_turnaround_s": 90.0,
            },
            {
                "cycle_id": "c2",
                "utc": "2026-12-02T10:00:00Z",
                "scar_to_gate_turnaround_s": 60.0,
            },
        ],
    )
    _write_jsonl(
        ops / "capability_ledger.jsonl",
        [
            {"cycle_id": "c1", "utc": "2026-12-01T10:05:00Z", "invoked": True, "effective": False},
            {"cycle_id": "c1", "utc": "2026-12-01T10:06:00Z", "invoked": True, "effective": True},
            {"cycle_id": "c2", "utc": "2026-12-02T10:05:00Z", "invoked": True, "effective": True},
            {"cycle_id": "c2", "utc": "2026-12-02T10:06:00Z", "invoked": True, "effective": True},
        ],
    )
    _write_jsonl(
        ops / "release_receipts.jsonl",
        [
            {"cycle_id": "c1", "utc": "2026-12-01T11:00:00Z", "release_latency_s": 240.0},
            {"cycle_id": "c2", "utc": "2026-12-02T11:00:00Z", "release_latency_s": 150.0},
        ],
    )
    _write_jsonl(
        ops / "smartscript_reuse.jsonl",
        [
            {
                "cycle_id": "c1",
                "utc": "2026-12-01T10:30:00Z",
                "tokens_saved": 1200,
                "wall_ms_saved": 800,
                "usd_saved": 0.15,
                "reuse_hits": 2,
            },
            {
                "cycle_id": "c2",
                "utc": "2026-12-02T10:30:00Z",
                "tokens_saved": 3000,
                "wall_ms_saved": 2000,
                "usd_saved": 0.45,
                "reuse_hits": 5,
            },
        ],
    )

    loaded = load_rsi_cycle_snapshots(repo)
    assert len(loaded) == 2
    by_id = {s.cycle_id: s for s in loaded}
    assert {"c1", "c2"}.issubset(by_id)

    assert by_id["c1"].scar_to_gate_turnaround_s == pytest.approx(90.0)
    assert by_id["c2"].scar_to_gate_turnaround_s == pytest.approx(60.0)

    assert by_id["c1"].capability_effectiveness_ratio == pytest.approx(0.5)
    assert by_id["c2"].capability_effectiveness_ratio == pytest.approx(1.0)

    assert by_id["c1"].release_latency_s == pytest.approx(240.0)
    assert by_id["c2"].release_latency_s == pytest.approx(150.0)

    assert by_id["c1"].smartscript_reuse_savings["tokens_saved"] == pytest.approx(1200.0)
    assert by_id["c1"].smartscript_reuse_savings["wall_ms_saved"] == pytest.approx(800.0)
    assert by_id["c1"].smartscript_reuse_savings["usd_saved"] == pytest.approx(0.15)
    assert by_id["c1"].smartscript_reuse_savings["reuse_hits"] == pytest.approx(2.0)

    assert by_id["c2"].smartscript_reuse_savings["tokens_saved"] == pytest.approx(3000.0)
    assert by_id["c2"].smartscript_reuse_savings["wall_ms_saved"] == pytest.approx(2000.0)
    assert by_id["c2"].smartscript_reuse_savings["usd_saved"] == pytest.approx(0.45)
    assert by_id["c2"].smartscript_reuse_savings["reuse_hits"] == pytest.approx(5.0)

    scorecard = compute_longitudinal_scorecard(repo)
    assert scorecard["cycle_count"] == 2
    assert scorecard["overall_direction"] == "improving"


# ---------------------------------------------------------------------------
# 4. Core 4 Longitudinal Trend Metrics
# ---------------------------------------------------------------------------


def _improving_four_cycles() -> list[dict[str, Any]]:
    return [
        {
            "cycle_id": "c1",
            "timestamp_utc": "2026-12-01T00:00:00Z",
            "scar_to_gate_turnaround_s": 200.0,
            "capability_effectiveness_ratio": 0.40,
            "release_latency_s": 400.0,
            "smartscript_reuse_savings": {
                "tokens_saved": 1000.0,
                "wall_ms_saved": 500.0,
                "usd_saved": 0.10,
                "reuse_hits": 1.0,
            },
        },
        {
            "cycle_id": "c2",
            "timestamp_utc": "2026-12-02T00:00:00Z",
            "scar_to_gate_turnaround_s": 150.0,
            "capability_effectiveness_ratio": 0.55,
            "release_latency_s": 300.0,
            "smartscript_reuse_savings": {
                "tokens_saved": 2500.0,
                "wall_ms_saved": 1100.0,
                "usd_saved": 0.30,
                "reuse_hits": 3.0,
            },
        },
        {
            "cycle_id": "c3",
            "timestamp_utc": "2026-12-03T00:00:00Z",
            "scar_to_gate_turnaround_s": 100.0,
            "capability_effectiveness_ratio": 0.72,
            "release_latency_s": 220.0,
            "smartscript_reuse_savings": {
                "tokens_saved": 4000.0,
                "wall_ms_saved": 2000.0,
                "usd_saved": 0.55,
                "reuse_hits": 6.0,
            },
        },
        {
            "cycle_id": "c4",
            "timestamp_utc": "2026-12-04T00:00:00Z",
            "scar_to_gate_turnaround_s": 60.0,
            "capability_effectiveness_ratio": 0.88,
            "release_latency_s": 140.0,
            "smartscript_reuse_savings": {
                "tokens_saved": 6000.0,
                "wall_ms_saved": 3500.0,
                "usd_saved": 0.90,
                "reuse_hits": 10.0,
            },
        },
    ]


def test_core_four_improving_trends_and_breakdown(tmp_path: Path) -> None:
    cycles = _improving_four_cycles()
    for c in cycles:
        record_cycle_snapshot(tmp_path, c)

    scorecard = compute_longitudinal_scorecard(tmp_path)
    assert scorecard["cycle_count"] == 4
    assert scorecard["overall_direction"] == "improving"
    assert scorecard["watchdog"]["status"] == "healthy"
    assert scorecard["watchdog"]["alert_count"] == 0

    metrics = scorecard["metrics"]

    turnaround = metrics["scar_to_gate_turnaround_s"]
    assert turnaround["direction_preference"] == "lower_is_better"
    assert turnaround["first_value"] == pytest.approx(200.0)
    assert turnaround["latest_value"] == pytest.approx(60.0)
    assert turnaround["absolute_delta"] == pytest.approx(-140.0)
    assert turnaround["pct_delta"] == pytest.approx(-70.0)
    assert turnaround["direction"] == "improving"
    assert turnaround["consecutive_degradation_streak"] == 0
    assert turnaround["sample_count"] == 4

    cap = metrics["capability_effectiveness_ratio"]
    assert cap["direction_preference"] == "higher_is_better"
    assert cap["first_value"] == pytest.approx(0.40)
    assert cap["latest_value"] == pytest.approx(0.88)
    assert cap["absolute_delta"] == pytest.approx(0.48)
    assert cap["pct_delta"] == pytest.approx(120.0)
    assert cap["direction"] == "improving"
    assert cap["sample_count"] == 4

    rel = metrics["release_latency_s"]
    assert rel["direction_preference"] == "lower_is_better"
    assert rel["first_value"] == pytest.approx(400.0)
    assert rel["latest_value"] == pytest.approx(140.0)
    assert rel["absolute_delta"] == pytest.approx(-260.0)
    assert rel["pct_delta"] == pytest.approx(-65.0)
    assert rel["direction"] == "improving"
    assert rel["sample_count"] == 4

    reuse = metrics["smartscript_reuse_savings"]
    assert reuse["direction_preference"] == "higher_is_better"
    assert reuse["direction"] == "improving"
    assert reuse["sample_count"] == 4
    breakdown = reuse["breakdown"]
    assert {"tokens_saved", "wall_ms_saved", "usd_saved", "reuse_hits"}.issubset(breakdown)
    assert breakdown["tokens_saved"]["first_value"] == pytest.approx(1000.0)
    assert breakdown["tokens_saved"]["latest_value"] == pytest.approx(6000.0)
    assert breakdown["tokens_saved"]["direction"] == "improving"
    assert breakdown["wall_ms_saved"]["direction"] == "improving"
    assert breakdown["usd_saved"]["direction"] == "improving"
    assert breakdown["reuse_hits"]["direction"] == "improving"


def test_pct_delta_zero_division_safety() -> None:
    zero_to_zero = [
        {"cycle_id": "c1", "scar_to_gate_turnaround_s": 0.0},
        {"cycle_id": "c2", "scar_to_gate_turnaround_s": 0.0},
    ]
    sc0 = compute_longitudinal_scorecard(cycles=zero_to_zero)
    m0 = sc0["metrics"]["scar_to_gate_turnaround_s"]
    assert m0["pct_delta"] == pytest.approx(0.0)
    assert m0["direction"] == "stable"

    zero_to_ten = [
        {"cycle_id": "c1", "scar_to_gate_turnaround_s": 0.0},
        {"cycle_id": "c2", "scar_to_gate_turnaround_s": 10.0},
    ]
    sc10 = compute_longitudinal_scorecard(cycles=zero_to_ten)
    m10 = sc10["metrics"]["scar_to_gate_turnaround_s"]
    assert m10["pct_delta"] is None
    assert m10["absolute_delta"] == pytest.approx(10.0)
    assert m10["direction"] == "regressing"


def test_overall_direction_classifications() -> None:
    # Insufficient data (0 or 1 cycle)
    assert compute_longitudinal_scorecard(cycles=[])["overall_direction"] == "insufficient_data"
    assert (
        compute_longitudinal_scorecard(cycles=[{"cycle_id": "only", "release_latency_s": 100.0}])[
            "overall_direction"
        ]
        == "insufficient_data"
    )

    # Improving
    assert (
        compute_longitudinal_scorecard(cycles=_improving_four_cycles())["overall_direction"]
        == "improving"
    )

    # Regressing
    regressing = [
        {
            "cycle_id": "c1",
            "scar_to_gate_turnaround_s": 50.0,
            "capability_effectiveness_ratio": 0.90,
            "release_latency_s": 100.0,
        },
        {
            "cycle_id": "c2",
            "scar_to_gate_turnaround_s": 90.0,
            "capability_effectiveness_ratio": 0.70,
            "release_latency_s": 180.0,
        },
    ]
    assert compute_longitudinal_scorecard(cycles=regressing)["overall_direction"] == "regressing"

    # Stable
    stable = [
        {
            "cycle_id": "c1",
            "scar_to_gate_turnaround_s": 100.0,
            "capability_effectiveness_ratio": 0.80,
            "release_latency_s": 200.0,
        },
        {
            "cycle_id": "c2",
            "scar_to_gate_turnaround_s": 100.0,
            "capability_effectiveness_ratio": 0.80,
            "release_latency_s": 200.0,
        },
    ]
    assert compute_longitudinal_scorecard(cycles=stable)["overall_direction"] == "stable"

    # Mixed
    mixed = [
        {
            "cycle_id": "c1",
            "scar_to_gate_turnaround_s": 100.0,
            "capability_effectiveness_ratio": 0.80,
        },
        {
            "cycle_id": "c2",
            "scar_to_gate_turnaround_s": 60.0,  # improving
            "capability_effectiveness_ratio": 0.50,  # regressing
        },
    ]
    assert compute_longitudinal_scorecard(cycles=mixed)["overall_direction"] == "mixed"


# ---------------------------------------------------------------------------
# 5. Consecutive-Cycle Regression Watchdog
# ---------------------------------------------------------------------------


def test_watchdog_single_dip_does_not_alert() -> None:
    cycles = [
        {"cycle_id": "c1", "release_latency_s": 10.0},
        {"cycle_id": "c2", "release_latency_s": 15.0},  # 1 degradation transition
    ]
    result = evaluate_regression_watchdog(cycles, min_consecutive_cycles=2)
    assert result["status"] == "healthy"
    assert result["alert_count"] == 0
    assert result["alerts"] == []


def test_watchdog_two_consecutive_degradations_warning_lower_is_better() -> None:
    cycles = [
        {"cycle_id": "c1", "release_latency_s": 10.0},
        {"cycle_id": "c2", "release_latency_s": 15.0},
        {"cycle_id": "c3", "release_latency_s": 22.0},
    ]
    result = evaluate_regression_watchdog(cycles, min_consecutive_cycles=2)
    assert result["status"] == "regression_detected"
    assert result["alert_count"] == 1
    alert = result["alerts"][0]
    assert alert["kind"] == "consecutive_regression"
    assert alert["metric"] == "release_latency_s"
    assert alert["consecutive_cycles"] == 2
    assert alert["severity"] == "warning"
    assert alert["delta_total"] == pytest.approx(12.0)
    assert alert["series_tail"] == [10.0, 15.0, 22.0]
    assert alert["cycle_ids"] == ["c1", "c2", "c3"]
    assert isinstance(alert["recommended_action"], str) and alert["recommended_action"].strip()


def test_watchdog_two_consecutive_degradations_warning_higher_is_better() -> None:
    cycles = [
        {"cycle_id": "c1", "capability_effectiveness_ratio": 0.90},
        {"cycle_id": "c2", "capability_effectiveness_ratio": 0.80},
        {"cycle_id": "c3", "capability_effectiveness_ratio": 0.65},
    ]
    result = evaluate_regression_watchdog(cycles, min_consecutive_cycles=2)
    assert result["status"] == "regression_detected"
    assert result["alert_count"] == 1
    alert = result["alerts"][0]
    assert alert["kind"] == "consecutive_regression"
    assert alert["metric"] == "capability_effectiveness_ratio"
    assert alert["consecutive_cycles"] == 2
    assert alert["severity"] == "warning"
    assert alert["delta_total"] == pytest.approx(-0.25)
    assert alert["series_tail"] == [0.90, 0.80, 0.65]
    assert alert["cycle_ids"] == ["c1", "c2", "c3"]
    assert isinstance(alert["recommended_action"], str) and alert["recommended_action"].strip()


def test_watchdog_three_plus_degradations_escalates_to_critical() -> None:
    cycles = [
        {"cycle_id": "c1", "scar_to_gate_turnaround_s": 10.0},
        {"cycle_id": "c2", "scar_to_gate_turnaround_s": 20.0},
        {"cycle_id": "c3", "scar_to_gate_turnaround_s": 35.0},
        {"cycle_id": "c4", "scar_to_gate_turnaround_s": 55.0},
    ]
    result = evaluate_regression_watchdog(cycles, min_consecutive_cycles=2)
    assert result["status"] == "regression_detected"
    assert result["alert_count"] == 1
    alert = result["alerts"][0]
    assert alert["severity"] == "critical"
    assert alert["consecutive_cycles"] == 3
    assert alert["delta_total"] == pytest.approx(45.0)
    assert alert["cycle_ids"] == ["c1", "c2", "c3", "c4"]


def test_watchdog_micro_jitter_within_epsilon_does_not_alert() -> None:
    rel_cycles = [
        {"cycle_id": "c1", "release_latency_s": 100.0},
        {"cycle_id": "c2", "release_latency_s": 100.00001},
        {"cycle_id": "c3", "release_latency_s": 100.00002},
    ]
    res_rel = evaluate_regression_watchdog(
        rel_cycles, min_consecutive_cycles=2, relative_epsilon=1e-4
    )
    assert res_rel["status"] == "healthy"
    assert res_rel["alert_count"] == 0

    abs_cycles = [
        {"cycle_id": "c1", "release_latency_s": 10.0},
        {"cycle_id": "c2", "release_latency_s": 10.2},
        {"cycle_id": "c3", "release_latency_s": 10.4},
    ]
    res_abs = evaluate_regression_watchdog(
        abs_cycles, min_consecutive_cycles=2, absolute_epsilon=0.5
    )
    assert res_abs["status"] == "healthy"
    assert res_abs["alert_count"] == 0


def test_watchdog_detects_pendulum_oscillation() -> None:
    cycles = [
        {"cycle_id": "c1", "scar_to_gate_turnaround_s": 10.0},
        {"cycle_id": "c2", "scar_to_gate_turnaround_s": 30.0},
        {"cycle_id": "c3", "scar_to_gate_turnaround_s": 10.0},
        {"cycle_id": "c4", "scar_to_gate_turnaround_s": 30.0},
        {"cycle_id": "c5", "scar_to_gate_turnaround_s": 10.0},
    ]
    result = evaluate_regression_watchdog(cycles, min_consecutive_cycles=2)
    assert result["status"] == "pendulum_detected"
    assert result["pendulum_count"] == 1
    p_alert = result["pendulum_alerts"][0]
    assert p_alert["kind"] == "pendulum_oscillation"
    assert p_alert["metric"] == "scar_to_gate_turnaround_s"


# ---------------------------------------------------------------------------
# 6. Integration with compute_compounding_scorecard & formatters
# ---------------------------------------------------------------------------


def test_compounding_scorecard_integration_formatting_and_latency(tmp_path: Path) -> None:
    repo = tmp_path / "integrated_repo"
    for cycle in _improving_four_cycles():
        record_cycle_snapshot(repo, cycle)

    scorecard = compute_compounding_scorecard(repo)
    assert scorecard["elapsed_ms"] < 100.0
    assert "longitudinal_rsi" in scorecard

    long_summary = scorecard["longitudinal_rsi"]
    assert long_summary["cycle_count"] == 4
    assert long_summary["overall_direction"] == "improving"
    assert long_summary["watchdog_status"] == "healthy"
    assert long_summary["alert_count"] == 0
    assert long_summary["pendulum_count"] == 0
    assert "metrics_summary" in long_summary

    rendered_comp = format_compounding_scorecard(scorecard)
    assert "Longitudinal RSI" in rendered_comp
    assert "[unmeasured]" not in rendered_comp

    # Longitudinal formatter renders alerts when regressions exist.
    reg_cycles = [
        {"cycle_id": "r1", "release_latency_s": 10.0},
        {"cycle_id": "r2", "release_latency_s": 18.0},
        {"cycle_id": "r3", "release_latency_s": 29.0},
    ]
    long_with_alerts = compute_longitudinal_scorecard(cycles=reg_cycles)
    rendered_long = format_longitudinal_scorecard(long_with_alerts)
    assert "release_latency_s" in rendered_long
    assert "regression_detected" in rendered_long or "alert" in rendered_long.lower()
    assert "[unmeasured]" not in rendered_long


def test_dataclasses_expose_to_dict() -> None:
    trend = MetricTrend(
        metric="release_latency_s",
        direction_preference="lower_is_better",
        first_value=10.0,
        latest_value=5.0,
        absolute_delta=-5.0,
        pct_delta=-50.0,
        direction="improving",
        consecutive_degradation_streak=0,
        sample_count=2,
        series=[{"cycle_id": "c1", "value": 10.0}, {"cycle_id": "c2", "value": 5.0}],
    )
    assert trend.to_dict()["direction"] == "improving"

    alert = RegressionAlert(
        metric="release_latency_s",
        consecutive_cycles=2,
        severity="warning",
        series_tail=[10.0, 15.0, 22.0],
        delta_total=12.0,
        recommended_action="Investigate release bottleneck",
        cycle_ids=["c1", "c2", "c3"],
    )
    assert alert.to_dict()["kind"] == "consecutive_regression"

    ls = LongitudinalScorecard(
        schema_version="1.0",
        generated_utc="2026-12-31T00:00:00Z",
        repo_root=".",
        elapsed_ms=1.2,
        cycle_count=0,
        cycles=[],
        metrics={},
        watchdog={"status": "insufficient_data", "alert_count": 0, "pendulum_count": 0},
        overall_direction="insufficient_data",
        source_paths=[],
    )
    assert ls.to_dict()["overall_direction"] == "insufficient_data"
