"""Behavioral and adversarial falsification tests for FW-2 role evolution telemetry verifier."""

from __future__ import annotations

import json

import pytest

from fractalpus.evolution_cells.persona_drift_guard import (
    EvolutionTelemetryVerdict,
    PersonaScorecard,
    evaluate_persona_drift_with_telemetry,
)
from fractalpus.evolution_cells.persona_drift_guard import (
    ShiftRoleTelemetry as ReexportedShiftRoleTelemetry,
)
from fractalpus.evolution_cells.persona_drift_guard import (
    verify_role_evolution_telemetry as reexported_verify,
)
from fractalpus.evolution_cells.role_evolution_telemetry_verifier import (
    SCHEMA_VERSION,
    ShiftRoleTelemetry,
    verify_role_evolution_telemetry,
)


def test_improving_trajectory_is_healthy() -> None:
    shifts = [
        ShiftRoleTelemetry(shift_id="s1", role_id="builder", shift_index=1, ci_first_pass_rate=0.72, retry_count=2, cost_usd=1.0, latency_ms=1000.0),
        ShiftRoleTelemetry(shift_id="s2", role_id="builder", shift_index=2, ci_first_pass_rate=0.80, retry_count=1, cost_usd=0.95, latency_ms=950.0),
        ShiftRoleTelemetry(shift_id="s3", role_id="builder", shift_index=3, ci_first_pass_rate=0.88, retry_count=1, cost_usd=0.90, latency_ms=900.0),
    ]
    verdict = verify_role_evolution_telemetry(shifts)

    assert verdict.schema_version == SCHEMA_VERSION
    assert verdict.role_id == "builder"
    assert verdict.healthy is True
    assert verdict.trend == "improving"
    assert verdict.rollback_recommended is False
    assert verdict.shifts_evaluated == ("s1", "s2", "s3")
    assert verdict.trend_slopes["ci_first_pass_rate"] > 0.05
    assert verdict.reasons == ()
    assert json.loads(verdict.to_json())["healthy"] is True


def test_stable_trajectory_is_healthy() -> None:
    shifts = [
        ShiftRoleTelemetry(shift_id="s1", shift_index=1, ci_first_pass_rate=0.85, retry_count=1),
        ShiftRoleTelemetry(shift_id="s2", shift_index=2, ci_first_pass_rate=0.85, retry_count=2),
        ShiftRoleTelemetry(shift_id="s3", shift_index=3, ci_first_pass_rate=0.85, retry_count=1),
    ]
    verdict = verify_role_evolution_telemetry(shifts)

    assert verdict.healthy is True
    assert verdict.trend == "stable"
    assert verdict.rollback_recommended is False
    assert verdict.trend_slopes["ci_first_pass_rate"] == pytest.approx(0.0)


def test_sustained_first_pass_drop_fails_closed() -> None:
    shifts = [
        ShiftRoleTelemetry(shift_id="s1", role_id="verifier", shift_index=1, ci_first_pass_rate=0.92, retry_count=1),
        ShiftRoleTelemetry(shift_id="s2", role_id="verifier", shift_index=2, ci_first_pass_rate=0.85, retry_count=1),
        ShiftRoleTelemetry(shift_id="s3", role_id="verifier", shift_index=3, ci_first_pass_rate=0.76, retry_count=1),
    ]
    verdict = verify_role_evolution_telemetry(shifts)

    assert verdict.healthy is False
    assert verdict.trend == "degrading"
    assert verdict.rollback_recommended is True
    assert "sustained_first_pass_drop" in verdict.reasons
    assert verdict.first_pass_drop_shifts == ("s2", "s3")
    assert "first_pass_drop" in verdict.shift_diagnostics["s3"]
    assert verdict.shift_diagnostics["s3"]["first_pass_drop"]["run_drop"] == pytest.approx(0.16)


def test_retry_count_spike_fails_closed() -> None:
    shifts = [
        ShiftRoleTelemetry(shift_id="s1", shift_index=1, ci_first_pass_rate=0.85, retry_count=1),
        ShiftRoleTelemetry(shift_id="s2", shift_index=2, ci_first_pass_rate=0.85, retry_count=1),
        ShiftRoleTelemetry(shift_id="s3", shift_index=3, ci_first_pass_rate=0.85, retry_count=6),
    ]
    verdict = verify_role_evolution_telemetry(shifts)

    assert verdict.healthy is False
    assert verdict.trend == "degrading"
    assert verdict.rollback_recommended is True
    assert "retry_count_spike" in verdict.reasons
    assert verdict.retry_spike_shifts == ("s3",)
    spike = verdict.shift_diagnostics["s3"]["retry_spike"]
    assert spike["baseline"] == pytest.approx(1.0)
    assert spike["actual"] == 6
    assert spike["delta"] == pytest.approx(5.0)
    assert spike["ratio"] == pytest.approx(6.0)


def test_optional_efficiency_regressions_fail_closed() -> None:
    shifts = [
        ShiftRoleTelemetry(shift_id="s1", shift_index=1, ci_first_pass_rate=0.90, cost_usd=1.0, latency_ms=500.0),
        ShiftRoleTelemetry(shift_id="s2", shift_index=2, ci_first_pass_rate=0.90, cost_usd=2.5, latency_ms=1200.0),
    ]
    verdict = verify_role_evolution_telemetry(
        shifts,
        max_cost_increase_ratio=0.5,
        max_latency_increase_ratio=0.5,
    )

    assert verdict.healthy is False
    assert verdict.rollback_recommended is True
    assert verdict.efficiency_regression_shifts == ("s2",)
    assert "cost_regression" in verdict.reasons
    assert "latency_regression" in verdict.reasons
    assert "cost_regression" in verdict.shift_diagnostics["s2"]
    assert "latency_regression" in verdict.shift_diagnostics["s2"]


def test_empty_and_single_shift_edge_cases() -> None:
    empty = verify_role_evolution_telemetry([])
    assert empty.healthy is False
    assert empty.trend == "insufficient_data"
    assert empty.rollback_recommended is False
    assert empty.reasons == ("empty_telemetry",)

    single = verify_role_evolution_telemetry(
        [ShiftRoleTelemetry(shift_id="s1", ci_first_pass_rate=0.9, retry_count=1)]
    )
    assert single.healthy is True
    assert single.trend == "stable"
    assert single.rollback_recommended is False
    assert single.moving_averages["ci_first_pass_rate"] == [0.9]
    assert single.trend_slopes["ci_first_pass_rate"] == 0.0


def test_validation_rejects_duplicates_and_invalid_ranges() -> None:
    with pytest.raises(ValueError, match="Duplicate shift_id"):
        verify_role_evolution_telemetry(
            [
                ShiftRoleTelemetry(shift_id="dup", ci_first_pass_rate=0.8),
                ShiftRoleTelemetry(shift_id="dup", ci_first_pass_rate=0.9),
            ]
        )

    with pytest.raises(ValueError, match="ci_first_pass_rate"):
        ShiftRoleTelemetry(shift_id="bad", ci_first_pass_rate=1.2)

    with pytest.raises(ValueError, match="retry_count"):
        ShiftRoleTelemetry(shift_id="bad", retry_count=-1)

    with pytest.raises(ValueError, match="cost_usd"):
        ShiftRoleTelemetry(shift_id="bad", cost_usd=-0.5)

    with pytest.raises(ValueError, match="latency_ms"):
        ShiftRoleTelemetry(shift_id="bad", latency_ms=-10.0)


def test_mapping_coercion_and_persona_drift_guard_integration() -> None:
    assert ReexportedShiftRoleTelemetry is ShiftRoleTelemetry
    assert reexported_verify is verify_role_evolution_telemetry

    baseline = [PersonaScorecard(repo="repo-alpha", pass_rate=0.80, mandatory_invariants=frozenset({"safe"}))]
    candidate = [PersonaScorecard(repo="repo-alpha", pass_rate=0.86, mandatory_invariants=frozenset({"safe"}))]

    healthy_result = evaluate_persona_drift_with_telemetry(
        baseline,
        candidate,
        [
            {"shift_id": "s1", "shift_index": 1, "ci_first_pass_rate": 0.80, "retry_count": 1},
            {"shift_id": "s2", "shift_index": 2, "ci_first_pass_rate": 0.86, "retry_count": 1},
        ],
    )
    assert healthy_result["approved"] is True
    assert healthy_result["rollback_recommended"] is False
    assert isinstance(healthy_result["telemetry_verdict"], EvolutionTelemetryVerdict)

    degrading_result = evaluate_persona_drift_with_telemetry(
        baseline,
        candidate,
        [
            {"shift_id": "s1", "shift_index": 1, "ci_first_pass_rate": 0.90, "retry_count": 1},
            {"shift_id": "s2", "shift_index": 2, "ci_first_pass_rate": 0.84, "retry_count": 1},
            {"shift_id": "s3", "shift_index": 3, "ci_first_pass_rate": 0.76, "retry_count": 1},
        ],
    )
    assert degrading_result["approved"] is False
    assert degrading_result["rollback_recommended"] is True
