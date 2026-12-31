"""Behavioral tests for S2-floor router hysteresis and zero-subprocess telemetry."""

from __future__ import annotations

import ast
import json
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.cascade.s2_floor_router import TierHysteresisController
from fractalpus.cascade.telemetry import (
    CASCADE_TIERS,
    build_bounded_telemetry_snapshot,
    collect_cascade_telemetry,
)


def test_hysteresis_escalates_only_after_sustained_pressure() -> None:
    ctrl = TierHysteresisController(escalate_threshold=2, recover_threshold=3, dwell_seconds=30.0)
    assert ctrl.select_tier_index(3, now=0.0) == 0

    # Single transient pressure signal must not escalate.
    r1 = ctrl.record_outcome(healthy=False, num_tiers=3, now=1.0, reason="transient_429")
    assert r1["transitioned"] is False
    assert r1["current_tier_index"] == 0
    assert r1["consecutive_pressure"] == 1

    # Second consecutive pressure signal escalates from tier 0 -> 1.
    r2 = ctrl.record_outcome(healthy=False, num_tiers=3, now=2.0, reason="sustained_429")
    assert r2["transitioned"] is True
    assert r2["direction"] == "escalate"
    assert r2["previous_tier_index"] == 0
    assert r2["current_tier_index"] == 1
    assert ctrl.select_tier_index(3, now=2.0) == 1


def test_hysteresis_blocks_premature_flap_back_during_dwell() -> None:
    ctrl = TierHysteresisController(escalate_threshold=2, recover_threshold=2, dwell_seconds=30.0)
    ctrl.record_outcome(healthy=False, num_tiers=3, now=10.0)
    ctrl.record_outcome(healthy=False, num_tiers=3, now=11.0)
    assert ctrl.select_tier_index(3, now=11.0) == 1

    # Two healthy outcomes BEFORE dwell expires must NOT step back down.
    ctrl.record_outcome(healthy=True, num_tiers=3, now=20.0)
    r_mid = ctrl.record_outcome(healthy=True, num_tiers=3, now=25.0)
    assert r_mid["transitioned"] is False
    assert r_mid["current_tier_index"] == 1
    assert r_mid["dwell_remaining_s"] > 0.0

    # Once dwell expires (11.0 + 30.0 = 41.0), healthy signal recovers cleanly.
    r_rec = ctrl.record_outcome(healthy=True, num_tiers=3, now=41.0)
    assert r_rec["transitioned"] is True
    assert r_rec["direction"] == "recover"
    assert r_rec["previous_tier_index"] == 1
    assert r_rec["current_tier_index"] == 0
    assert r_rec["dwell_remaining_s"] == 0.0


def test_telemetry_module_has_zero_subprocess_usage() -> None:
    telemetry_path = Path(__file__).resolve().parents[1] / "fractalpus" / "cascade" / "telemetry.py"
    source = telemetry_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "subprocess"
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "subprocess"


def test_bounded_telemetry_snapshot_is_deterministic_and_fixed_shape(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ts = "2026-12-30T12:00:00Z"
    routing_lines = [
        {
            "system": "s2_deepseek_floor",
            "model": "deepseek/deepseek-v4.1-flash-1214:floor",
            "provider_sort": "price",
            "cache_hit": False,
            "cost_usd": 0.001,
            "frontier_baseline_usd": 0.01,
            "arbitrage_saved_usd": 0.009,
            "latency_ms": 120.0,
            "ts_utc": ts,
        },
        {
            "system": "s2_deepseek_floor",
            "model": "deepseek/deepseek-v4.1-flash-1214:floor",
            "provider_sort": "price",
            "cache_hit": True,
            "cost_usd": 0.0,
            "frontier_baseline_usd": 0.01,
            "arbitrage_saved_usd": 0.01,
            "latency_ms": 2.0,
            "ts_utc": ts,
        },
    ]
    (ops_dir / "routing_ledger.jsonl").write_text(
        "\n".join(json.dumps(r) for r in routing_lines) + "\n",
        encoding="utf-8",
    )

    fixed_now = datetime(2026, 12, 31, 0, 0, 0, tzinfo=timezone.utc)
    full_a = collect_cascade_telemetry(tmp_path, since="24h", now=fixed_now)
    full_b = collect_cascade_telemetry(tmp_path, since="24h", now=fixed_now)

    snap_a = build_bounded_telemetry_snapshot(full_a)
    snap_b = build_bounded_telemetry_snapshot(full_b)

    assert snap_a == snap_b
    assert snap_a["subprocess_used"] is False
    for tier_name in CASCADE_TIERS:
        assert tier_name in snap_a["tiers"]
    assert snap_a["verifiable_savings_total_requests"] == 2
    assert snap_a["verifiable_savings_arbitrage_saved_usd"] == 0.019
    required_tier_fields = {
        "observed",
        "calls",
        "realized_spend_usd",
        "cost_metered",
        "p50_ms",
        "p95_ms",
    }
    assert required_tier_fields.issubset(snap_a["tiers"]["s0_blood"])
