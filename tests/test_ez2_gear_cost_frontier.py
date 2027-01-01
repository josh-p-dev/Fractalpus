"""Behavioral and adversarial tests for Pareto Gear Cost-Frontier Calibrator."""

from __future__ import annotations

import math

import pytest

from fractalpus.routing.gear_cost_frontier import (
    GearCostPoint,
    ParetoFrontierResult,
    compute_pareto_gear_frontier,
    select_frontier_gear,
)
from fractalpus.routing.s2_floor_arbitrage import select_pareto_optimal_s2_gear


def test_frontier_prunes_strictly_dominated_and_sorts_by_cost() -> None:
    points = [
        GearCostPoint(gear_id="tier-gamma", unit_cost_usd=0.05, quality_score=0.92),
        GearCostPoint(gear_id="tier-dominated", unit_cost_usd=0.04, quality_score=0.70),
        GearCostPoint(gear_id="tier-alpha", unit_cost_usd=0.01, quality_score=0.75),
        GearCostPoint(gear_id="tier-beta", unit_cost_usd=0.02, quality_score=0.85),
        GearCostPoint(gear_id="tier-expensive-dup", unit_cost_usd=0.06, quality_score=0.90),
    ]

    result = compute_pareto_gear_frontier(points)
    assert isinstance(result, ParetoFrontierResult)
    assert [pt.gear_id for pt in result.frontier] == [
        "tier-alpha",
        "tier-beta",
        "tier-gamma",
    ]
    assert [pt.gear_id for pt in result.dominated] == [
        "tier-dominated",
        "tier-expensive-dup",
    ]
    assert "tier-dominated" in result.pruned_reasons
    assert "tier-expensive-dup" in result.pruned_reasons
    assert result.calibrated_at_utc.endswith("Z")

    payload = result.to_dict()
    assert len(payload["frontier"]) == 3
    assert len(payload["dominated"]) == 2
    assert isinstance(payload["pruned_reasons"], dict)


def test_equal_cost_and_equal_quality_dominance() -> None:
    points = [
        GearCostPoint(gear_id="same-cost-high", unit_cost_usd=0.02, quality_score=0.88),
        GearCostPoint(gear_id="same-cost-low", unit_cost_usd=0.02, quality_score=0.80),
        GearCostPoint(gear_id="same-qual-cheap", unit_cost_usd=0.03, quality_score=0.90),
        GearCostPoint(gear_id="same-qual-costly", unit_cost_usd=0.07, quality_score=0.90),
    ]

    result = compute_pareto_gear_frontier(points)
    assert [pt.gear_id for pt in result.frontier] == [
        "same-cost-high",
        "same-qual-cheap",
    ]
    assert {pt.gear_id for pt in result.dominated} == {
        "same-cost-low",
        "same-qual-costly",
    }


def test_exact_tie_preserves_deterministic_order_without_crash() -> None:
    points = [
        GearCostPoint(
            gear_id="tier-slow",
            unit_cost_usd=0.02,
            quality_score=0.85,
            latency_ms=420.0,
        ),
        GearCostPoint(
            gear_id="tier-fast",
            unit_cost_usd=0.02,
            quality_score=0.85,
            latency_ms=110.0,
        ),
    ]

    result = compute_pareto_gear_frontier(points)
    assert [pt.gear_id for pt in result.frontier] == ["tier-fast", "tier-slow"]
    assert result.dominated == ()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"gear_id": "", "unit_cost_usd": 0.01, "quality_score": 0.5},
        {"gear_id": "bad-neg-cost", "unit_cost_usd": -0.001, "quality_score": 0.5},
        {"gear_id": "bad-nan-cost", "unit_cost_usd": math.nan, "quality_score": 0.5},
        {"gear_id": "bad-inf-cost", "unit_cost_usd": math.inf, "quality_score": 0.5},
        {"gear_id": "bad-qual-low", "unit_cost_usd": 0.01, "quality_score": -0.01},
        {"gear_id": "bad-qual-high", "unit_cost_usd": 0.01, "quality_score": 1.01},
        {"gear_id": "bad-qual-nan", "unit_cost_usd": 0.01, "quality_score": math.nan},
        {"gear_id": "bad-lat-neg", "unit_cost_usd": 0.01, "quality_score": 0.5, "latency_ms": -1.0},
        {"gear_id": "bad-lat-inf", "unit_cost_usd": 0.01, "quality_score": 0.5, "latency_ms": math.inf},
        {"gear_id": "bad-samples", "unit_cost_usd": 0.01, "quality_score": 0.5, "sample_count": 0},
    ],
)
def test_validation_fails_closed(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        GearCostPoint(**kwargs)  # type: ignore[arg-type]


def test_select_frontier_gear_modes_and_unsatisfiable() -> None:
    points = [
        GearCostPoint(gear_id="tier-alpha", unit_cost_usd=0.01, quality_score=0.70),
        GearCostPoint(gear_id="tier-beta", unit_cost_usd=0.03, quality_score=0.86),
        GearCostPoint(gear_id="tier-gamma", unit_cost_usd=0.08, quality_score=0.95),
    ]
    frontier = compute_pareto_gear_frontier(points)

    # No constraints -> lowest cost
    assert select_frontier_gear(frontier) == frontier.frontier[0]

    # min_quality only -> lowest cost satisfying
    picked = select_frontier_gear(frontier, min_quality=0.80)
    assert picked is not None and picked.gear_id == "tier-beta"

    # max_unit_cost_usd only -> highest quality satisfying
    picked = select_frontier_gear(frontier, max_unit_cost_usd=0.05)
    assert picked is not None and picked.gear_id == "tier-beta"

    # Both constraints -> lowest cost satisfying
    picked = select_frontier_gear(points, min_quality=0.80, max_unit_cost_usd=0.09)
    assert picked is not None and picked.gear_id == "tier-beta"

    # Unsatisfiable -> None (no invented fallback cap)
    assert select_frontier_gear(frontier, min_quality=0.99) is None
    assert select_frontier_gear(frontier, max_unit_cost_usd=0.005) is None
    assert select_frontier_gear([]) is None

    with pytest.raises(ValueError):
        select_frontier_gear(frontier, min_quality=1.5)
    with pytest.raises(ValueError):
        select_frontier_gear(frontier, max_unit_cost_usd=-0.1)


def test_select_pareto_optimal_s2_gear_wiring() -> None:
    telemetry = [
        GearCostPoint(gear_id="s2-fast-low", unit_cost_usd=0.005, quality_score=0.68),
        GearCostPoint(gear_id="s2-dominated", unit_cost_usd=0.020, quality_score=0.65),
        GearCostPoint(gear_id="s2-balanced", unit_cost_usd=0.015, quality_score=0.88),
        GearCostPoint(gear_id="s2-peak", unit_cost_usd=0.040, quality_score=0.94),
    ]
    best = select_pareto_optimal_s2_gear(
        telemetry, min_quality=0.85, max_unit_cost_usd=0.05
    )
    assert best is not None
    assert best.gear_id == "s2-balanced"
