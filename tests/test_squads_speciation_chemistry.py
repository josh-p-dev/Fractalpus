"""Behavioral tests for SQ-1 (#5919): fail-closed validation & deterministic scoring."""

from __future__ import annotations

import math
import pytest

from fractalpus.squads.personality_chemistry import (
    AdaptiveBAIRacingEliminator,
    BigFiveProfileV1,
    measure_persona_reliability,
    normal_mixture_confidence_radius,
)
from fractalpus.squads.speciation_engine import select_complementary_roster


class TestFailClosedTraitAndScoreValidation:
    """Reject malformed types (incl. bool), NaN/Inf, and out-of-range values."""

    def test_measure_persona_reliability_rejects_bool_and_non_numeric(self) -> None:
        with pytest.raises(TypeError):
            measure_persona_reliability([True, 0.8])  # type: ignore[list-item]
        with pytest.raises(TypeError):
            measure_persona_reliability([(True, 1.0), (0.5, 0.5)])  # type: ignore[list-item]
        with pytest.raises(TypeError):
            measure_persona_reliability("0.5")  # type: ignore[arg-type]

    def test_measure_persona_reliability_rejects_nan_inf_and_out_of_range(self) -> None:
        with pytest.raises(ValueError):
            measure_persona_reliability([math.nan, 0.7])
        with pytest.raises(ValueError):
            measure_persona_reliability([math.inf, 0.7])
        with pytest.raises(ValueError):
            measure_persona_reliability([1.5, 0.7])
        with pytest.raises(ValueError):
            measure_persona_reliability([-0.1, 0.7])
        with pytest.raises(ValueError):
            measure_persona_reliability([])

    def test_measure_persona_reliability_rejects_bad_pair_arity(self) -> None:
        with pytest.raises(ValueError):
            measure_persona_reliability([(0.1, 0.2, 0.3), (0.4, 0.5)])  # type: ignore[list-item]

    def test_normal_mixture_confidence_radius_rejects_bool_and_nan(self) -> None:
        with pytest.raises(TypeError):
            normal_mixture_confidence_radius(True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            normal_mixture_confidence_radius(10, num_arms=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            normal_mixture_confidence_radius(10, num_arms=1)
        with pytest.raises(ValueError):
            normal_mixture_confidence_radius(10, sigma=math.nan)
        with pytest.raises(ValueError):
            normal_mixture_confidence_radius(10, rho=math.inf)
        with pytest.raises(ValueError):
            normal_mixture_confidence_radius(10, alpha=math.nan)

    def test_bai_eliminator_rejects_bool_and_nan_scores(self) -> None:
        elim = AdaptiveBAIRacingEliminator(["arm_a", "arm_b"])
        with pytest.raises(TypeError):
            elim.record("arm_a", True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            elim.record("arm_a", math.nan)
        with pytest.raises(ValueError):
            elim.record("arm_a", math.inf)

    def test_big_five_profile_rejects_invalid_poles(self) -> None:
        with pytest.raises(ValueError):
            BigFiveProfileV1("+", "-", "?", "-", "+")


class TestRosterValidationAndDeterminism:
    """select_complementary_roster fails closed on bad input and is order-independent."""

    def test_roster_rejects_missing_member_id(self) -> None:
        with pytest.raises(ValueError):
            select_complementary_roster([{"role": "builder", "skills": ["python"]}])

    def test_roster_rejects_non_mapping_candidate(self) -> None:
        with pytest.raises(TypeError):
            select_complementary_roster(["not-a-dict"])  # type: ignore[list-item]

    def test_roster_rejects_bool_and_nan_base_fitness(self) -> None:
        with pytest.raises(TypeError):
            select_complementary_roster(
                [{"member_id": "m1", "role": "builder", "base_fitness": True}]
            )
        with pytest.raises(ValueError):
            select_complementary_roster(
                [{"member_id": "m1", "role": "builder", "base_fitness": math.nan}]
            )
        with pytest.raises(ValueError):
            select_complementary_roster(
                [{"member_id": "m1", "role": "builder", "base_fitness": math.inf}]
            )

    def test_roster_selection_is_independent_of_input_order(self) -> None:
        cand_a = {
            "member_id": "alpha",
            "role": "builder",
            "skills": ["python"],
            "synergy_tags": ["tests"],
            "owned_globs": ["src/a/**"],
            "base_fitness": 0.5,
        }
        cand_b = {
            "member_id": "beta",
            "role": "builder",
            "skills": ["python"],
            "synergy_tags": ["tests"],
            "owned_globs": ["src/b/**"],
            "base_fitness": 0.5,
        }
        r1 = select_complementary_roster([cand_a, cand_b], required_skills=["python"])
        r2 = select_complementary_roster([cand_b, cand_a], required_skills=["python"])
        assert [m["member_id"] for m in r1["selected"]] == [
            m["member_id"] for m in r2["selected"]
        ]
        assert r1["total_chemistry_score"] == r2["total_chemistry_score"]
