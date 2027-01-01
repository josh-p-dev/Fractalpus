"""Behavioral tests for Multi-Seat 4-Gear ROI & Token/Latency Scorer (#7539)."""

from __future__ import annotations

import math

import pytest

from fractalpus.feature_bench.four_gear_roi_scorer import (
    FOUR_GEAR_SPECS,
    GEAR_S0,
    GEAR_S1,
    GEAR_S2,
    GEAR_S2_5,
    MODEL_SLUG_DEEPSEEK_V4_1_FLASH,
    GearExecutionEvent,
    score_multi_seat_four_gear,
)
from fractalpus.feature_bench.swe_lancer_economic_scorer import (
    EconomicTaskRecord,
    score_economic_with_four_gear,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0


def test_four_gear_specs_use_canonical_model_slugs() -> None:
    assert FOUR_GEAR_SPECS[GEAR_S1].model_slug == MODEL_SLUG_JEV_1_16_0
    assert FOUR_GEAR_SPECS[GEAR_S2].model_slug == MODEL_SLUG_DEEPSEEK_V4_1_FLASH
    assert set(FOUR_GEAR_SPECS.keys()) == {GEAR_S0, GEAR_S1, GEAR_S2, GEAR_S2_5}


def test_score_multi_seat_four_gear_aggregation_and_savings() -> None:
    events = [
        GearExecutionEvent(
            seat_id="seat-1",
            session_id="sess-a",
            gear=GEAR_S0,
            tokens_used=0.0,
            latency_ms=20.0,
            cost_usd=0.0,
            baseline_tokens=1000.0,
            baseline_latency_ms=500.0,
            baseline_cost_usd=0.10,
            freshness_score=1.0,
        ),
        GearExecutionEvent(
            seat_id="seat-1",
            session_id="sess-a",
            gear=GEAR_S1,
            tokens_used=120.0,
            latency_ms=80.0,
            cost_usd=0.01,
            baseline_tokens=1000.0,
            baseline_latency_ms=500.0,
            baseline_cost_usd=0.10,
            freshness_score=0.95,
        ),
        GearExecutionEvent(
            seat_id="seat-2",
            session_id="sess-b",
            gear=GEAR_S2,
            tokens_used=300.0,
            latency_ms=200.0,
            cost_usd=0.03,
            baseline_tokens=1000.0,
            baseline_latency_ms=500.0,
            baseline_cost_usd=0.10,
            freshness_score=0.9,
        ),
        GearExecutionEvent(
            seat_id="seat-2",
            session_id="sess-b",
            gear=GEAR_S2_5,
            tokens_used=1000.0,
            latency_ms=500.0,
            cost_usd=0.10,
            baseline_tokens=1000.0,
            baseline_latency_ms=500.0,
            baseline_cost_usd=0.10,
            freshness_score=0.85,
            passed=False,
        ),
    ]

    report = score_multi_seat_four_gear(events)
    assert report.seat_count == 2
    assert report.session_count == 2
    assert report.total_events == 4
    assert report.passed_events == 3
    assert report.pass_rate == pytest.approx(0.75)

    assert report.total_tokens == pytest.approx(1420.0)
    assert report.baseline_total_tokens == pytest.approx(4000.0)
    assert report.tokens_saved == pytest.approx(2580.0)
    assert report.token_savings_ratio == pytest.approx(2580.0 / 4000.0)

    assert report.total_latency_ms == pytest.approx(800.0)
    assert report.baseline_total_latency_ms == pytest.approx(2000.0)
    assert report.latency_saved_ms == pytest.approx(1200.0)
    assert report.concurrent_makespan_ms == pytest.approx(700.0)
    assert report.concurrency_speedup_factor == pytest.approx(800.0 / 700.0)

    assert report.total_cost_usd == pytest.approx(0.14)
    assert report.baseline_total_cost_usd == pytest.approx(0.40)
    assert report.cost_saved_usd == pytest.approx(0.26)
    assert report.cost_savings_ratio == pytest.approx(0.26 / 0.40)
    assert report.net_roi_ratio == pytest.approx(0.26 / 0.14)
    assert report.compounding_factor > 1.0

    for gear in (GEAR_S0, GEAR_S1, GEAR_S2, GEAR_S2_5):
        assert report.gear_breakdown[gear].event_count == 1
        assert report.gear_breakdown[gear].hit_rate == pytest.approx(0.25)

    as_dict = report.to_dict()
    assert as_dict["seat_count"] == 2
    assert GEAR_S1 in as_dict["gear_breakdown"]


def test_empty_events_raises() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        score_multi_seat_four_gear([])


def test_zero_baseline_returns_zero_ratios() -> None:
    events = [
        GearExecutionEvent(
            seat_id="seat-1",
            session_id="sess-0",
            gear=GEAR_S0,
            tokens_used=0.0,
            latency_ms=10.0,
            cost_usd=0.0,
        )
    ]
    report = score_multi_seat_four_gear(events, concurrent_makespan_ms=0.0)
    assert report.token_savings_ratio == 0.0
    assert report.latency_savings_ratio == 0.0
    assert report.cost_savings_ratio == 0.0
    assert report.net_roi_ratio == 0.0
    assert report.concurrency_speedup_factor == 0.0


@pytest.mark.parametrize(
    ("kwargs", "exc_type"),
    [
        ({"tokens_used": True}, TypeError),
        ({"latency_ms": math.nan}, ValueError),
        ({"cost_usd": math.inf}, ValueError),
        ({"cost_usd": -0.01}, ValueError),
        ({"latency_ms": -1.0}, ValueError),
        ({"freshness_score": 1.2}, ValueError),
        ({"gear": "S9"}, ValueError),
    ],
)
def test_event_validation_rejects_invalid_inputs(
    kwargs: dict[str, object],
    exc_type: type[BaseException],
) -> None:
    base: dict[str, object] = {
        "seat_id": "seat-1",
        "session_id": "sess-1",
        "gear": GEAR_S1,
        "tokens_used": 10.0,
        "latency_ms": 50.0,
        "cost_usd": 0.01,
    }
    base.update(kwargs)
    with pytest.raises(exc_type):
        GearExecutionEvent(**base)  # type: ignore[arg-type]


def test_swe_lancer_economic_with_four_gear_integration() -> None:
    records = [
        EconomicTaskRecord(
            task_id="t-1",
            system_id="fractalpus-swarm",
            verified_deliverable_value_usd=500.0,
            compute_api_cost_usd=2.0,
            passed=True,
        )
    ]
    events = [
        GearExecutionEvent(
            seat_id="seat-1",
            session_id="sess-1",
            gear=GEAR_S0,
            tokens_used=0.0,
            latency_ms=15.0,
            cost_usd=0.0,
            baseline_tokens=800.0,
            baseline_latency_ms=400.0,
            baseline_cost_usd=0.08,
        )
    ]
    combined = score_economic_with_four_gear(records, events)
    assert combined["economic"]["system_id"] == "fractalpus-swarm"
    assert combined["four_gear"]["tokens_saved"] == pytest.approx(800.0)
