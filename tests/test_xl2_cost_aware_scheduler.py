"""Behavioral tests for XL-2 cost-aware VOI 4-tier SmartScript dispatch scheduler."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.voi_planner.cost_aware_scheduler import (
    BackpressureSignal,
    BudgetEnvelope,
    CostAwareVOIScheduler,
    DispatchTask,
    DispatchTier,
    ProvenanceMode,
    TierStats,
    main,
)


def test_optimal_tier_selection_across_uncertainty_and_risk() -> None:
    scheduler = CostAwareVOIScheduler(provenance_mode=ProvenanceMode.SYNTHETIC_TEST)

    low_task = DispatchTask(
        task_id="low-uncertainty",
        uncertainty=0.05,
        risk=0.0,
        value_weight=0.2,
    )
    low_receipt = scheduler.schedule(low_task)
    assert low_receipt.deferred is False
    assert low_receipt.chosen_tier == DispatchTier.S0.value

    high_unc_task = DispatchTask(
        task_id="high-uncertainty",
        uncertainty=0.95,
        risk=0.2,
        value_weight=3.0,
    )
    high_unc_receipt = scheduler.schedule(high_unc_task)
    assert high_unc_receipt.deferred is False
    assert high_unc_receipt.chosen_tier in {
        DispatchTier.S1.value,
        DispatchTier.S2.value,
        DispatchTier.S2_5.value,
    }
    assert high_unc_receipt.chosen_tier != DispatchTier.S0.value

    high_risk_task = DispatchTask(
        task_id="high-risk-irreversible",
        uncertainty=0.85,
        risk=0.9,
        irreversible=True,
        value_weight=4.0,
    )
    high_risk_receipt = scheduler.schedule(high_risk_task)
    assert high_risk_receipt.deferred is False
    assert high_risk_receipt.chosen_tier in {
        DispatchTier.S2.value,
        DispatchTier.S2_5.value,
    }


def test_historical_tier_effectiveness_shifts_chosen_tier() -> None:
    task = DispatchTask(
        task_id="history-shift",
        uncertainty=0.9,
        risk=0.5,
        value_weight=3.0,
    )
    baseline = CostAwareVOIScheduler(provenance_mode=ProvenanceMode.SYNTHETIC_TEST)
    baseline_receipt = baseline.schedule(task)
    assert baseline_receipt.chosen_tier is not None
    winner = DispatchTier(baseline_receipt.chosen_tier)

    degraded = CostAwareVOIScheduler(
        tier_history={
            winner: TierStats(
                success_rate=0.05,
                calibration_score=0.05,
                sample_count=25,
            )
        },
        provenance_mode=ProvenanceMode.SYNTHETIC_TEST,
    )
    degraded_receipt = degraded.schedule(task)
    assert degraded_receipt.deferred is False
    assert degraded_receipt.chosen_tier is not None
    assert degraded_receipt.chosen_tier != winner.value


def test_budget_exhaustion_downgrade_and_full_deferral() -> None:
    scheduler = CostAwareVOIScheduler(provenance_mode=ProvenanceMode.SYNTHETIC_TEST)
    task = DispatchTask(
        task_id="budget-sensitive",
        uncertainty=0.85,
        risk=0.9,
        irreversible=True,
        value_weight=4.0,
    )

    # Tight USD budget blocks expensive tiers (S2 / S2.5) and downgrades to affordable tier.
    downgrade_receipt = scheduler.schedule(task, budget=BudgetEnvelope(max_usd=0.005))
    assert downgrade_receipt.deferred is False
    assert downgrade_receipt.chosen_tier in {
        DispatchTier.S0.value,
        DispatchTier.S1.value,
    }
    rejected_by_tier = {
        alt.tier: alt.reason for alt in downgrade_receipt.rejected_alternatives
    }
    assert rejected_by_tier[DispatchTier.S2.value] == "usd_budget_exceeded"
    assert rejected_by_tier[DispatchTier.S2_5.value] == "usd_budget_exceeded"

    # Zero remaining latency makes even S0 unaffordable -> full deferral.
    defer_receipt = scheduler.schedule(task, budget=BudgetEnvelope(max_latency_ms=1.0))
    assert defer_receipt.deferred is True
    assert defer_receipt.chosen_tier is None
    assert defer_receipt.defer_reason == "budget_exhausted"
    assert defer_receipt.fallback_chain == []


def test_http_429_backpressure_downgrade_and_deferral() -> None:
    scheduler = CostAwareVOIScheduler(provenance_mode=ProvenanceMode.SYNTHETIC_TEST)
    bp = BackpressureSignal(http_429=True, retry_after_seconds=12.5)

    low_risk = DispatchTask(task_id="bp-low-risk", uncertainty=0.2, risk=0.1)
    low_receipt = scheduler.schedule(low_risk, backpressure=bp)
    assert low_receipt.deferred is False
    assert low_receipt.chosen_tier == DispatchTier.S0.value
    assert all(
        alt.reason == "rate_limited_429"
        for alt in low_receipt.rejected_alternatives
        if alt.tier != DispatchTier.S0.value
    )

    high_risk = DispatchTask(
        task_id="bp-high-risk",
        uncertainty=0.8,
        risk=0.85,
        irreversible=True,
    )
    high_receipt = scheduler.schedule(high_risk, backpressure=bp)
    assert high_receipt.deferred is True
    assert high_receipt.chosen_tier is None
    assert high_receipt.defer_reason == "rate_limited_429_defer"
    assert high_receipt.retry_after_seconds == pytest.approx(12.5)


def test_ram_pressure_and_latency_spike_block_expected_tiers() -> None:
    scheduler = CostAwareVOIScheduler(provenance_mode=ProvenanceMode.SYNTHETIC_TEST)
    task = DispatchTask(
        task_id="resource-pressure",
        uncertainty=0.9,
        risk=0.9,
        irreversible=True,
        value_weight=4.0,
    )

    ram_bp = BackpressureSignal(ram_usage_ratio=0.92, ram_pressure_threshold=0.85)
    ram_receipt = scheduler.schedule(task, backpressure=ram_bp)
    assert ram_receipt.deferred is False
    assert ram_receipt.chosen_tier != DispatchTier.S2_5.value
    ram_reasons = {alt.tier: alt.reason for alt in ram_receipt.rejected_alternatives}
    assert ram_reasons[DispatchTier.S2_5.value] == "high_ram_pressure"

    lat_bp = BackpressureSignal(latency_spike_ratio=2.5, latency_spike_threshold=2.0)
    lat_receipt = scheduler.schedule(task, backpressure=lat_bp)
    assert lat_receipt.deferred is False
    assert lat_receipt.chosen_tier not in {
        DispatchTier.S2.value,
        DispatchTier.S2_5.value,
    }
    lat_reasons = {alt.tier: alt.reason for alt in lat_receipt.rejected_alternatives}
    assert lat_reasons[DispatchTier.S2.value] == "latency_spike_backpressure"
    assert lat_reasons[DispatchTier.S2_5.value] == "latency_spike_backpressure"


@pytest.mark.parametrize(
    "mode",
    [
        ProvenanceMode.LIVE_EXECUTION,
        ProvenanceMode.DRY_RUN,
        ProvenanceMode.SYNTHETIC_TEST,
    ],
)
def test_provenance_receipt_completeness_and_honesty(mode: ProvenanceMode) -> None:
    scheduler = CostAwareVOIScheduler(provenance_mode=mode)
    task = DispatchTask(
        task_id=f"receipt-{mode.value}",
        uncertainty=0.6,
        risk=0.4,
        value_weight=2.0,
    )
    receipt = scheduler.schedule(task)
    payload = receipt.to_dict()

    assert payload["provenance_mode"] == mode.value
    assert payload["task_id"] == task.task_id
    assert payload["chosen_tier"] is not None
    assert payload["chosen_voi_score"] is not None
    assert isinstance(payload["rationale"], str) and payload["rationale"]
    assert {"tokens", "latency_ms", "usd"}.issubset(payload["cost_estimate"])
    assert "remaining_usd" in payload["budget_status"]
    assert "rate_limited" in payload["backpressure_status"]

    alts = payload["rejected_alternatives"]
    assert len(alts) == 3
    for alt in alts:
        assert "tier" in alt
        assert "voi_score" in alt
        assert alt["voi_delta"] is not None
        assert alt["voi_delta"] == pytest.approx(
            alt["voi_score"] - payload["chosen_voi_score"],
            abs=1e-5,
        )


def test_cli_entrypoint_valid_and_invalid_input(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    valid_path = tmp_path / "valid_task.json"
    valid_path.write_text(
        json.dumps(
            {
                "task": {
                    "task_id": "cli-valid-1",
                    "uncertainty": 0.4,
                    "risk": 0.2,
                    "value_weight": 1.5,
                },
                "budget": {"max_usd": 0.05},
            }
        ),
        encoding="utf-8",
    )

    rc = main(["--input", str(valid_path), "--provenance-mode", "dry_run"])
    assert rc == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["task_id"] == "cli-valid-1"
    assert data["provenance_mode"] == "dry_run"
    assert data["chosen_tier"] is not None

    invalid_path = tmp_path / "invalid_task.json"
    invalid_path.write_text(json.dumps({"not_a_task": {}}), encoding="utf-8")

    rc_bad = main(["--input", str(invalid_path)])
    assert rc_bad == 2
    err_captured = capsys.readouterr()
    err_data = json.loads(err_captured.err)
    assert "error" in err_data


def test_allocator_wires_cost_aware_scheduler() -> None:
    from fractalpus.voi_planner.allocator import VoIScoutAllocator

    allocator = VoIScoutAllocator(targets=[])
    receipt = allocator.schedule_smartscript_dispatch(
        task_id="allocator-wired-1",
        uncertainty=0.8,
        risk=0.7,
        irreversible=True,
        value_weight=2.0,
        provenance_mode="synthetic_test",
    )
    assert receipt["task_id"] == "allocator-wired-1"
    assert receipt["provenance_mode"] == "synthetic_test"
    assert receipt["chosen_tier"] in {"S1", "S2", "S2.5"}
    assert receipt["deferred"] is False
    assert {"tokens", "latency_ms", "usd"}.issubset(receipt["cost_estimate"])

