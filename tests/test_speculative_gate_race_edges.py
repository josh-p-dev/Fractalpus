"""Fail-closed edge tests for speculative uncertainty gate and worktree race (TD-3 #6578)."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.speculative import (
    CandidateOutcome,
    SpeculationArmV1,
    SpeculativeWorktreeRace,
    evaluate_speculation_k,
)
from fractalpus.speculative.uncertainty_gate import (
    JEV_STATUS_LIVE,
    JEV_STATUS_UNAVAILABLE,
    evaluate_uncertainty_threshold_gate,
    validate_uncertainty_signals,
    validate_unit_score,
)


def _make_arm(arm_id: str = "arm-1") -> SpeculationArmV1:
    return SpeculationArmV1(
        arm_id=arm_id,
        model_family="gemini",
        model_slug="gemini-test",
        prompt_strategy="direct_minimal",
        role_bias="minimal_diff",
    )


def _make_jev_stub(uncertainty: Any, coupling: Any, *, call_id: str = "jev-edge-001"):
    def _stub(
        state: Any,
        questions: list[dict[str, Any]],
        **kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "status": "ok",
            "call_id": call_id,
            "answers": {
                "epistemic_uncertainty": {"score": uncertainty},
                "coupling_risk": {"score": coupling},
            },
        }

    return _stub


# ---------------------------------------------------------------------------
# uncertainty_gate.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_value",
    [
        math.nan,
        math.inf,
        -math.inf,
        True,
        False,
        None,
        "0.5",
        "invalid",
        -0.001,
        1.001,
        -100.0,
        2.0,
    ],
)
def test_validate_unit_score_rejects_invalid_values(bad_value: Any) -> None:
    with pytest.raises(ValueError):
        validate_unit_score(bad_value, field_name="test_score")


@pytest.mark.parametrize("good_value", [0, 0.0, 0.25, 0.5, 1, 1.0])
def test_validate_unit_score_accepts_unit_interval(good_value: float) -> None:
    result = validate_unit_score(good_value, field_name="test_score")
    assert isinstance(result, float)
    assert math.isfinite(result)
    assert 0.0 <= result <= 1.0


@pytest.mark.parametrize("bad_signals", [None, [], ("a", "b"), "not-a-mapping", 42])
def test_validate_uncertainty_signals_rejects_non_mapping(bad_signals: Any) -> None:
    with pytest.raises(TypeError):
        validate_uncertainty_signals(bad_signals)


@pytest.mark.parametrize(
    "incomplete",
    [
        {},
        {"epistemic_uncertainty": 0.5},
        {"coupling_risk": 0.5},
    ],
)
def test_validate_uncertainty_signals_rejects_missing_fields(
    incomplete: dict[str, Any],
) -> None:
    with pytest.raises(ValueError, match="missing required uncertainty signal"):
        validate_uncertainty_signals(incomplete)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"signals": None},
        {"signals": {}},
        {"signals": {"epistemic_uncertainty": 0.5}},
        {"signals": {"epistemic_uncertainty": math.nan, "coupling_risk": 0.2}},
        {"signals": {"epistemic_uncertainty": 0.2, "coupling_risk": math.inf}},
        {
            "signals": {"epistemic_uncertainty": 0.2, "coupling_risk": 0.2},
            "uncertainty_threshold": math.nan,
        },
        {
            "signals": {"epistemic_uncertainty": 0.2, "coupling_risk": 0.2},
            "coupling_threshold": math.inf,
        },
        {
            "signals": {"epistemic_uncertainty": 0.2, "coupling_risk": 0.2},
            "failure_streak": True,
        },
        {
            "signals": {"epistemic_uncertainty": 0.2, "coupling_risk": 0.2},
            "failure_streak": False,
        },
        {
            "signals": {"epistemic_uncertainty": 0.2, "coupling_risk": 0.2},
            "failure_streak": -1,
        },
    ],
)
def test_evaluate_uncertainty_threshold_gate_fails_closed(
    kwargs: dict[str, Any],
) -> None:
    decision = evaluate_uncertainty_threshold_gate(**kwargs)
    assert decision.valid is False
    assert decision.trigger is False
    assert decision.k == 1
    assert decision.error


def test_evaluate_uncertainty_threshold_gate_valid_low_and_high() -> None:
    low = evaluate_uncertainty_threshold_gate(
        {"epistemic_uncertainty": 0.1, "coupling_risk": 0.2},
        failure_streak=0,
    )
    assert low.valid is True
    assert low.trigger is False
    assert low.k == 1
    assert low.error is None

    high = evaluate_uncertainty_threshold_gate(
        {"epistemic_uncertainty": 0.85, "coupling_risk": 0.75},
        failure_streak=1,
    )
    assert high.valid is True
    assert high.trigger is True
    assert high.k == 3
    assert high.error is None


@pytest.mark.parametrize("bad_streak", [True, False, -1, -5, "bad"])
def test_evaluate_speculation_k_rejects_invalid_failure_streak(bad_streak: Any) -> None:
    plan = evaluate_speculation_k(
        {"task": "check invalid streak"},
        failure_streak=bad_streak,
        jev_client=_make_jev_stub(0.9, 0.9),
    )
    assert plan.k == 1
    assert plan.jev_status == JEV_STATUS_UNAVAILABLE
    assert plan.degraded_reason == "invalid_failure_streak"


@pytest.mark.parametrize(
    ("uncertainty", "coupling"),
    [
        (math.nan, 0.3),
        (0.3, math.nan),
        (math.inf, 0.3),
        (0.3, -math.inf),
    ],
)
def test_evaluate_speculation_k_fails_closed_on_non_finite_jev_scores(
    uncertainty: float,
    coupling: float,
) -> None:
    plan = evaluate_speculation_k(
        {"task": "non-finite scores from jev"},
        jev_client=_make_jev_stub(uncertainty, coupling),
    )
    assert plan.k == 1
    assert plan.jev_status == JEV_STATUS_UNAVAILABLE
    assert plan.epistemic_uncertainty is None
    assert plan.coupling_risk is None
    assert plan.degraded_reason == "jev_invalid_scores"


def test_evaluate_speculation_k_valid_low_and_high_paths() -> None:
    low = evaluate_speculation_k(
        {"task": "simple deterministic fix"},
        failure_streak=0,
        jev_client=_make_jev_stub(0.1, 0.1, call_id="jev-low-edge"),
    )
    assert low.k == 1
    assert low.jev_status == JEV_STATUS_LIVE
    assert low.jev_call_id == "jev-low-edge"

    high = evaluate_speculation_k(
        {"task": "complex cross-subsystem change"},
        failure_streak=2,
        jev_client=_make_jev_stub(0.85, 0.8, call_id="jev-high-edge"),
    )
    assert high.k == 3
    assert high.jev_status == JEV_STATUS_LIVE
    assert high.jev_call_id == "jev-high-edge"


# ---------------------------------------------------------------------------
# worktree_race.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_ram",
    [math.nan, math.inf, -math.inf, -1.0, True, False],
)
def test_worktree_race_rejects_invalid_ram_min_free_mb(
    tmp_path: Path, bad_ram: Any
) -> None:
    with pytest.raises(ValueError, match="ram_min_free_mb"):
        SpeculativeWorktreeRace(tmp_path, [_make_arm()], ram_min_free_mb=bad_ram)


@pytest.mark.parametrize(
    "bad_cpu",
    [math.nan, math.inf, -math.inf, -0.1, 100.1, True, False],
)
def test_worktree_race_rejects_invalid_cpu_high_water_pct(
    tmp_path: Path, bad_cpu: Any
) -> None:
    with pytest.raises(ValueError, match="cpu_high_water_pct"):
        SpeculativeWorktreeRace(tmp_path, [_make_arm()], cpu_high_water_pct=bad_cpu)


@pytest.mark.parametrize(
    "pressure",
    [
        {"free_ram_mb": math.nan, "cpu_pct": 10.0},
        {"free_ram_mb": math.inf, "cpu_pct": 10.0},
        {"free_ram_mb": True, "cpu_pct": 10.0},
        {"free_ram_mb": "not-a-number", "cpu_pct": 10.0},
        {"free_ram_mb": 4096.0, "cpu_pct": math.nan},
        {"free_ram_mb": 4096.0, "cpu_pct": math.inf},
        {"free_ram_mb": 4096.0, "cpu_pct": False},
        {"free_ram_mb": 4096.0, "cpu_pct": "high"},
    ],
)
def test_under_pressure_fails_closed_on_invalid_telemetry(
    tmp_path: Path, pressure: dict[str, Any]
) -> None:
    race = SpeculativeWorktreeRace(
        tmp_path,
        [_make_arm()],
        ram_min_free_mb=512.0,
        cpu_high_water_pct=90.0,
    )
    assert race._under_pressure(pressure) is True


def test_under_pressure_returns_false_for_healthy_finite_values(tmp_path: Path) -> None:
    race = SpeculativeWorktreeRace(
        tmp_path,
        [_make_arm()],
        ram_min_free_mb=512.0,
        cpu_high_water_pct=90.0,
    )
    assert race._under_pressure({"free_ram_mb": 2048.0, "cpu_pct": 25.5}) is False


@pytest.mark.parametrize("bad_status", ["error", "timeout"])
def test_apply_winner_patch_rejects_non_completed_outcome(
    tmp_path: Path, bad_status: str
) -> None:
    race = SpeculativeWorktreeRace(tmp_path, [_make_arm("arm-bad")])
    race._outcomes = [
        CandidateOutcome(
            arm_id="arm-bad",
            model_family="gemini",
            branch_name="spec/test/arm-bad",
            worktree_path=str(tmp_path / "wt-arm-bad"),
            status=bad_status,
            diff_patch="diff --git a/a.py b/a.py\n",
            files_changed=["a.py"],
            insertions=1,
            deletions=0,
            net_loc_delta=1,
            latency_ms=10.0,
            error="failed",
        )
    ]
    with pytest.raises(ValueError, match="Cannot apply patch from non-completed arm"):
        race.apply_winner_patch("arm-bad")


def test_apply_winner_patch_raises_key_error_for_unknown_arm(tmp_path: Path) -> None:
    race = SpeculativeWorktreeRace(tmp_path, [_make_arm("arm-1")])
    with pytest.raises(KeyError, match="missing-arm"):
        race.apply_winner_patch("missing-arm")
