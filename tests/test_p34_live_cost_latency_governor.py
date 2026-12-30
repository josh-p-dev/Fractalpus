"""Real-behavior tests for P34-3 Live Cost/Latency/Hit-Rate Governor & Scorecard."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID
from fractalpus.intel.hook_accelerators import (
    compute_compounding_routing_weights,
    distill_trace_candidates,
    load_live_tier_receipts,
    record_live_tier_receipt,
    resolve_floor_model,
    summarize_spooled_output,
    synthesize_lane_briefing,
)
from fractalpus.intel.openrouter_client import OPENROUTER_DEEPSEEK_V41_1214_MODEL
from fractalpus.telemetry.compounding_scorecard import (
    collect_compounding_scorecard,
    format_compounding_scorecard,
)


def test_resolve_floor_model_defaults_and_preserves_suffixes() -> None:
    expected_floor = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"

    assert resolve_floor_model() == expected_floor
    assert resolve_floor_model("") == expected_floor
    assert resolve_floor_model(OPENROUTER_DEEPSEEK_V41_1214_MODEL) == expected_floor
    assert resolve_floor_model(expected_floor) == expected_floor
    assert (
        resolve_floor_model(f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:batch")
        == f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:batch"
    )
    assert (
        resolve_floor_model(f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:nitro")
        == f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:nitro"
    )


def test_record_and_load_live_tier_receipts_persists_when_ops_exists(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    s0 = record_live_tier_receipt(
        tier="s0",
        action="summarize_spooled_output",
        latency_ms=1.5,
        success=True,
        cache_hit=True,
        ops_dir=ops_dir,
    )
    s1 = record_live_tier_receipt(
        tier="s1",
        action="triage_diff",
        latency_ms=42.0,
        success=True,
        ops_dir=ops_dir,
    )
    s2 = record_live_tier_receipt(
        tier="s2",
        action="synthesize_lane_briefing",
        latency_ms=310.0,
        success=True,
        cost_usd=0.00042,
        ops_dir=ops_dir,
    )

    receipts_file = ops_dir / "cost" / "live_tier_receipts.jsonl"
    assert receipts_file.is_file()
    raw_lines = [ln for ln in receipts_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(raw_lines) == 3
    parsed = [json.loads(ln) for ln in raw_lines]
    assert [r["tier"] for r in parsed] == ["s0", "s1", "s2"]

    loaded = load_live_tier_receipts(ops_dir=ops_dir)
    assert [r["tier"] for r in loaded] == ["s0", "s1", "s2"]
    assert s0["cost_usd"] == 0.0
    assert s1["model"] == HOSTED_JEV_MODEL_ID
    assert s2["model"] == f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"


def test_record_live_tier_receipt_fail_open_does_not_create_ops_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)

    missing_ops = tmp_path / ".ops"
    assert not missing_ops.exists()

    receipt = record_live_tier_receipt(
        tier="s0",
        action="summarize_spooled_output",
        latency_ms=0.8,
        success=True,
        ops_dir=missing_ops,
    )

    assert receipt["tier"] == "s0"
    assert not missing_ops.exists()
    assert load_live_tier_receipts(ops_dir=missing_ops) == []


def test_hosted_jev_honesty_defaults_and_no_fabricated_zero_cost(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    receipt = record_live_tier_receipt(
        tier="s1",
        action="classify_intent",
        latency_ms=55.25,
        success=True,
        ops_dir=ops_dir,
    )

    assert receipt["model"] == HOSTED_JEV_MODEL_ID
    assert receipt["endpoint"] == HOSTED_JEV_ENDPOINT
    assert receipt["provider"] == "hosted_jev"
    assert receipt["hosted_jev"] is True
    assert receipt["provenance"] == "hosted_jev_live"
    assert receipt["cost_usd"] is None

    loaded = load_live_tier_receipts(ops_dir=ops_dir)
    assert len(loaded) == 1
    assert loaded[0]["cost_usd"] is None
    assert loaded[0]["hosted_jev"] is True


def test_compute_compounding_routing_weights_unmeasured() -> None:
    result = compute_compounding_routing_weights([])

    for tier in ("s0", "s1", "s2"):
        assert result["tiers"][tier]["evidence_level"] == "unmeasured"

    caps = result["caps"]
    assert caps["daily_budget_usd"] is None
    assert caps["max_tokens"] is None
    assert caps["auto_provider_routing"] is True
    assert result["floor_model"] == f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"
    assert result["hosted_jev_model"] == HOSTED_JEV_MODEL_ID
    assert result["weights"]["s0"] + result["weights"]["s1"] + result["weights"]["s2"] == pytest.approx(
        1.0, abs=1e-5
    )


def test_compute_compounding_routing_weights_empirical_adaptation(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    # S0: fast, free, 100% hit, improving latency
    record_live_tier_receipt(
        tier="s0", action="log_spool", latency_ms=4.0, success=True, cache_hit=True, ops_dir=ops_dir
    )
    record_live_tier_receipt(
        tier="s0", action="log_spool", latency_ms=2.0, success=True, cache_hit=True, ops_dir=ops_dir
    )

    # S1: medium-latency hosted Jev, 100% hit
    record_live_tier_receipt(
        tier="s1", action="jev_score", latency_ms=90.0, success=True, cost_usd=0.00005, ops_dir=ops_dir
    )
    record_live_tier_receipt(
        tier="s1", action="jev_score", latency_ms=70.0, success=True, cost_usd=0.00004, ops_dir=ops_dir
    )

    # S2: slower, higher-cost :floor, 50% hit
    record_live_tier_receipt(
        tier="s2", action="briefing", latency_ms=500.0, success=True, cost_usd=0.002, ops_dir=ops_dir
    )
    record_live_tier_receipt(
        tier="s2", action="briefing", latency_ms=400.0, success=False, cost_usd=0.001, ops_dir=ops_dir
    )

    result = compute_compounding_routing_weights(ops_dir=ops_dir)
    tiers = result["tiers"]

    assert tiers["s0"]["hit_rate_pct"] == 100.0
    assert tiers["s0"]["avg_latency_ms"] == pytest.approx(3.0, abs=1e-3)
    assert tiers["s0"]["cost_per_task_usd"] == 0.0
    assert tiers["s0"]["before_latency_ms"] == pytest.approx(4.0, abs=1e-3)
    assert tiers["s0"]["after_latency_ms"] == pytest.approx(2.0, abs=1e-3)
    assert tiers["s0"]["delta_latency_ms"] == pytest.approx(-2.0, abs=1e-3)

    assert tiers["s1"]["hit_rate_pct"] == 100.0
    assert tiers["s1"]["avg_latency_ms"] == pytest.approx(80.0, abs=1e-3)
    assert tiers["s1"]["cost_per_task_usd"] == pytest.approx(0.000045, abs=1e-9)
    assert tiers["s1"]["delta_latency_ms"] == pytest.approx(-20.0, abs=1e-3)
    assert tiers["s1"]["delta_cost_usd"] == pytest.approx(-0.00001, abs=1e-9)

    assert tiers["s2"]["hit_rate_pct"] == 50.0
    assert tiers["s2"]["avg_latency_ms"] == pytest.approx(450.0, abs=1e-3)
    assert tiers["s2"]["cost_per_task_usd"] == pytest.approx(0.0015, abs=1e-9)
    assert tiers["s2"]["delta_latency_ms"] == pytest.approx(-100.0, abs=1e-3)
    assert tiers["s2"]["delta_cost_usd"] == pytest.approx(-0.001, abs=1e-9)

    weights = result["weights"]
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-5)
    assert weights["s0"] > weights["s1"] > weights["s2"]


def test_end_to_end_hook_accelerators_and_compounding_scorecard(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()

    # Unmeasured baseline before any receipts are recorded.
    unmeasured_report = collect_compounding_scorecard(tmp_path)
    unmeasured_gov = unmeasured_report["metrics"]["live_cost_latency_governor"]
    assert unmeasured_gov["evidence_level"] == "unmeasured"

    # Run all three real hook accelerators (S0 deterministic path) writing into tmp_path/.ops.
    large_log = ("FAILED tests/test_sample.py::test_boom\nAssertionError: mismatch\n" * 200)
    summarize_spooled_output(large_log, enabled=False, ops_dir=ops_dir)
    synthesize_lane_briefing("Short context for lane briefing.", enabled=False, ops_dir=ops_dir)
    distill_trace_candidates(
        ["AssertionError: timeout in worker", "pytest -q tests/test_sample.py"],
        enabled=False,
        ops_dir=ops_dir,
    )

    # Record hosted S1 and S2 :floor live receipts into the same .ops dir.
    record_live_tier_receipt(
        tier="s1",
        action="triage_scope",
        latency_ms=48.0,
        success=True,
        ops_dir=ops_dir,
    )
    record_live_tier_receipt(
        tier="s2",
        action="synthesize_lane_briefing",
        latency_ms=260.0,
        success=True,
        cost_usd=0.00035,
        ops_dir=ops_dir,
    )

    report = collect_compounding_scorecard(tmp_path)
    gov = report["metrics"]["live_cost_latency_governor"]
    assert gov["evidence_level"] == "live_verified"

    assert gov["hit_rate_pct"]["before"] is not None
    assert gov["hit_rate_pct"]["after"] is not None
    assert gov["hit_rate_pct"]["delta"] is not None

    assert gov["latency_ms"]["before"] is not None
    assert gov["latency_ms"]["after"] is not None
    assert gov["latency_ms"]["delta"] is not None

    assert gov["cost_per_task_usd"]["before"] is not None
    assert gov["cost_per_task_usd"]["after"] is not None
    assert gov["cost_per_task_usd"]["delta"] is not None

    jev_prov = gov["hosted_jev_provenance"]
    assert jev_prov["observed"] is True
    assert jev_prov["local_only_claimed"] is False
    assert HOSTED_JEV_MODEL_ID in jev_prov["models"]

    breakdown = report["metrics"]["four_system_cost_roi"]["breakdown"]
    assert breakdown["s0_blood"] >= 3
    assert breakdown["s1_jev"] >= 1
    assert breakdown["s2_embedded"] >= 1

    rendered = format_compounding_scorecard(report)
    assert "Release-Over-Release Compounding Scorecard" in rendered
    assert "Live cost/latency/hit-rate governor" in rendered
    assert "[live_verified]" in rendered
