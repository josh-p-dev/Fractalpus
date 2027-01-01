"""Tests for FK-1 #8960 Contextual Thompson/Pareto Cold-Start Prior Calibrator."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.routing.cold_start_prior_calibrator import (
    ColdStartPrior,
    HistoricalArmSummary,
    calibrate_cold_start_prior,
)
from fractalpus.routing.gear_cost_frontier import (
    GearCostPoint,
    build_cold_start_gear_point,
    compute_pareto_gear_frontier,
    select_frontier_gear,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CALIBRATOR_PATH = REPO_ROOT / "fractalpus" / "routing" / "cold_start_prior_calibrator.py"


def _assert_utc_z_timestamp(value: str) -> None:
    assert isinstance(value, str)
    assert value.endswith("Z"), f"Expected UTC Z timestamp, got {value!r}"
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert parsed.tzinfo == timezone.utc


class TestCalibrateColdStartPrior:
    def test_strong_history_produces_informative_damped_prior(self) -> None:
        history = [
            HistoricalArmSummary(
                arm_id="arm-alpha",
                tier="tier-fast",
                context_key="ctx-code",
                total_reward=18.0,
                sample_count=20,
                mean_unit_cost_usd=0.002,
            ),
            HistoricalArmSummary(
                arm_id="arm-beta",
                tier="tier-fast",
                context_key="ctx-code",
                total_reward=27.0,
                sample_count=30,
                mean_unit_cost_usd=0.006,
            ),
            # Non-matching entries must be ignored.
            HistoricalArmSummary(
                arm_id="arm-other-tier",
                tier="tier-deep",
                context_key="ctx-code",
                total_reward=1.0,
                sample_count=50,
                mean_unit_cost_usd=0.99,
            ),
            HistoricalArmSummary(
                arm_id="arm-other-ctx",
                tier="tier-fast",
                context_key="ctx-summary",
                total_reward=0.0,
                sample_count=50,
                mean_unit_cost_usd=0.99,
            ),
        ]

        prior = calibrate_cold_start_prior(
            history,
            tier="tier-fast",
            context_key="ctx-code",
            base_alpha=1.0,
            base_beta=1.0,
            damping_factor=0.25,
            prior_strength_scale=10.0,
            default_unit_cost_usd=0.05,
        )

        # Total matched samples = 50, total reward = 45 -> mean_reward = 0.9
        # Weighted cost = (20*0.002 + 30*0.006) / 50 = 0.0044
        expected_raw = 50.0 * 0.25
        expected_weight = (10.0 * expected_raw) / (10.0 + expected_raw)
        expected_alpha = 1.0 + expected_weight * 0.9
        expected_beta = 1.0 + expected_weight * 0.1

        assert prior.tier == "tier-fast"
        assert prior.context_key == "ctx-code"
        assert prior.matched_arm_count == 2
        assert prior.alpha > prior.beta
        assert prior.expected_quality > 0.5
        assert math.isclose(prior.effective_sample_weight, expected_weight, rel_tol=1e-12)
        assert prior.effective_sample_weight < 10.0
        assert math.isclose(prior.alpha, expected_alpha, rel_tol=1e-12)
        assert math.isclose(prior.beta, expected_beta, rel_tol=1e-12)
        assert math.isclose(
            prior.expected_quality,
            expected_alpha / (expected_alpha + expected_beta),
            rel_tol=1e-12,
        )
        assert math.isclose(prior.prior_expected_cost_usd, 0.0044, rel_tol=1e-12)
        _assert_utc_z_timestamp(prior.calibrated_at_utc)

    def test_effective_weight_is_monotonic_and_bounded_for_huge_sample_counts(self) -> None:
        scale = 10.0
        weights: list[float] = []
        for count in (1, 10, 100, 10_000, 10_000_000):
            prior = calibrate_cold_start_prior(
                [
                    HistoricalArmSummary(
                        arm_id="arm-scale",
                        tier="tier-fast",
                        context_key="ctx-code",
                        total_reward=0.8 * count,
                        sample_count=count,
                        mean_unit_cost_usd=0.003,
                    )
                ],
                tier="tier-fast",
                context_key="ctx-code",
                damping_factor=0.25,
                prior_strength_scale=scale,
            )
            assert 0.0 < prior.effective_sample_weight < scale
            weights.append(prior.effective_sample_weight)

        assert weights == sorted(weights)
        assert len(set(weights)) == len(weights)

    def test_zero_damping_preserves_base_beta_with_zero_effective_weight(self) -> None:
        prior = calibrate_cold_start_prior(
            [
                HistoricalArmSummary(
                    arm_id="arm-zero-damp",
                    tier="tier-fast",
                    context_key="ctx-code",
                    total_reward=9.0,
                    sample_count=10,
                    mean_unit_cost_usd=0.007,
                )
            ],
            tier="tier-fast",
            context_key="ctx-code",
            base_alpha=1.0,
            base_beta=1.0,
            damping_factor=0.0,
        )
        assert prior.matched_arm_count == 1
        assert prior.effective_sample_weight == 0.0
        assert prior.alpha == 1.0
        assert prior.beta == 1.0
        assert prior.expected_quality == 0.5
        assert math.isclose(prior.prior_expected_cost_usd, 0.007, rel_tol=1e-12)

    def test_empty_history_falls_back_to_neutral_prior(self) -> None:
        prior = calibrate_cold_start_prior(
            [],
            tier="tier-fast",
            context_key="ctx-code",
            default_unit_cost_usd=0.012,
        )
        assert prior.alpha == 1.0
        assert prior.beta == 1.0
        assert prior.expected_quality == 0.5
        assert prior.effective_sample_weight == 0.0
        assert prior.matched_arm_count == 0
        assert prior.prior_expected_cost_usd == 0.012
        _assert_utc_z_timestamp(prior.calibrated_at_utc)

    @pytest.mark.parametrize(
        ("hist_tier", "hist_ctx"),
        [
            ("tier-slow", "ctx-code"),
            ("tier-fast", "ctx-other"),
            ("tier-slow", "ctx-other"),
        ],
    )
    def test_non_matching_history_falls_back_to_neutral_prior(
        self, hist_tier: str, hist_ctx: str
    ) -> None:
        prior = calibrate_cold_start_prior(
            [
                HistoricalArmSummary(
                    arm_id="arm-mismatch",
                    tier=hist_tier,
                    context_key=hist_ctx,
                    total_reward=10.0,
                    sample_count=10,
                    mean_unit_cost_usd=0.25,
                )
            ],
            tier="tier-fast",
            context_key="ctx-code",
            default_unit_cost_usd=0.015,
        )
        assert prior.alpha == 1.0
        assert prior.beta == 1.0
        assert prior.expected_quality == 0.5
        assert prior.effective_sample_weight == 0.0
        assert prior.matched_arm_count == 0
        assert prior.prior_expected_cost_usd == 0.015

    def test_custom_base_prior_used_on_fallback(self) -> None:
        prior = calibrate_cold_start_prior(
            [],
            tier="tier-fast",
            context_key="ctx-code",
            base_alpha=2.0,
            base_beta=6.0,
            default_unit_cost_usd=0.02,
        )
        assert prior.alpha == 2.0
        assert prior.beta == 6.0
        assert math.isclose(prior.expected_quality, 0.25, rel_tol=1e-12)
        assert prior.prior_expected_cost_usd == 0.02


class TestValidationFailClosed:
    @pytest.mark.parametrize("bad_reward", [-0.1, math.nan, math.inf, -math.inf, 11.0])
    def test_summary_rejects_invalid_total_reward(self, bad_reward: float) -> None:
        with pytest.raises(ValueError):
            HistoricalArmSummary(
                arm_id="arm-alpha",
                tier="tier-fast",
                context_key="ctx-code",
                total_reward=bad_reward,
                sample_count=10,
                mean_unit_cost_usd=0.01,
            )

    @pytest.mark.parametrize("bad_cost", [-0.01, math.nan, math.inf, -math.inf])
    def test_summary_rejects_invalid_cost(self, bad_cost: float) -> None:
        with pytest.raises(ValueError):
            HistoricalArmSummary(
                arm_id="arm-alpha",
                tier="tier-fast",
                context_key="ctx-code",
                total_reward=5.0,
                sample_count=10,
                mean_unit_cost_usd=bad_cost,
            )

    @pytest.mark.parametrize("bad_samples", [0, -5, 1.5])
    def test_summary_rejects_invalid_sample_count(self, bad_samples: float) -> None:
        with pytest.raises(ValueError):
            HistoricalArmSummary(
                arm_id="arm-alpha",
                tier="tier-fast",
                context_key="ctx-code",
                total_reward=0.0,
                sample_count=bad_samples,  # type: ignore[arg-type]
                mean_unit_cost_usd=0.01,
            )

    @pytest.mark.parametrize("field_name", ["arm_id", "tier", "context_key"])
    @pytest.mark.parametrize("bad_text", ["", "   "])
    def test_summary_rejects_empty_identifiers(self, field_name: str, bad_text: str) -> None:
        kwargs: dict[str, object] = {
            "arm_id": "arm-alpha",
            "tier": "tier-fast",
            "context_key": "ctx-code",
            "total_reward": 1.0,
            "sample_count": 2,
            "mean_unit_cost_usd": 0.01,
        }
        kwargs[field_name] = bad_text
        with pytest.raises(ValueError):
            HistoricalArmSummary(**kwargs)  # type: ignore[arg-type]

    @pytest.mark.parametrize("field_name", ["arm_id", "tier", "context_key"])
    def test_summary_rejects_non_string_identifiers(self, field_name: str) -> None:
        kwargs: dict[str, object] = {
            "arm_id": "arm-alpha",
            "tier": "tier-fast",
            "context_key": "ctx-code",
            "total_reward": 1.0,
            "sample_count": 2,
            "mean_unit_cost_usd": 0.01,
        }
        kwargs[field_name] = 123
        with pytest.raises(TypeError):
            HistoricalArmSummary(**kwargs)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "field_name", ["total_reward", "sample_count", "mean_unit_cost_usd"]
    )
    def test_summary_rejects_bool_numerics(self, field_name: str) -> None:
        kwargs: dict[str, object] = {
            "arm_id": "arm-alpha",
            "tier": "tier-fast",
            "context_key": "ctx-code",
            "total_reward": 1.0,
            "sample_count": 2,
            "mean_unit_cost_usd": 0.01,
        }
        kwargs[field_name] = True
        with pytest.raises(TypeError):
            HistoricalArmSummary(**kwargs)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("kwargs", "exc_type"),
        [
            ({"tier": ""}, ValueError),
            ({"context_key": "   "}, ValueError),
            ({"base_alpha": 0.0}, ValueError),
            ({"base_alpha": -1.0}, ValueError),
            ({"base_alpha": math.nan}, ValueError),
            ({"base_alpha": True}, TypeError),
            ({"base_beta": 0.0}, ValueError),
            ({"base_beta": -1.0}, ValueError),
            ({"base_beta": math.inf}, ValueError),
            ({"base_beta": False}, TypeError),
            ({"damping_factor": -0.01}, ValueError),
            ({"damping_factor": 1.01}, ValueError),
            ({"damping_factor": math.nan}, ValueError),
            ({"damping_factor": True}, TypeError),
            ({"prior_strength_scale": 0.0}, ValueError),
            ({"prior_strength_scale": -5.0}, ValueError),
            ({"prior_strength_scale": math.inf}, ValueError),
            ({"prior_strength_scale": True}, TypeError),
            ({"default_unit_cost_usd": -0.1}, ValueError),
            ({"default_unit_cost_usd": math.nan}, ValueError),
            ({"default_unit_cost_usd": False}, TypeError),
        ],
    )
    def test_calibrate_rejects_invalid_parameters(
        self, kwargs: dict[str, object], exc_type: type[Exception]
    ) -> None:
        call_kwargs: dict[str, object] = {
            "tier": "tier-fast",
            "context_key": "ctx-code",
        }
        call_kwargs.update(kwargs)
        with pytest.raises(exc_type):
            calibrate_cold_start_prior([], **call_kwargs)  # type: ignore[arg-type]

    def test_calibrate_rejects_non_summary_entry(self) -> None:
        with pytest.raises(TypeError):
            calibrate_cold_start_prior(
                [{"arm_id": "arm-alpha"}],  # type: ignore[list-item]
                tier="tier-fast",
                context_key="ctx-code",
            )

    def test_cold_start_prior_rejects_invalid_fields(self) -> None:
        with pytest.raises(ValueError):
            ColdStartPrior(
                tier="tier-fast",
                context_key="ctx-code",
                alpha=0.0,
                beta=1.0,
                expected_quality=0.5,
                prior_expected_cost_usd=0.01,
                effective_sample_weight=0.0,
                matched_arm_count=0,
                calibrated_at_utc="2027-01-01T00:00:00Z",
            )
        with pytest.raises(ValueError):
            ColdStartPrior(
                tier="tier-fast",
                context_key="ctx-code",
                alpha=1.0,
                beta=1.0,
                expected_quality=1.5,
                prior_expected_cost_usd=0.01,
                effective_sample_weight=0.0,
                matched_arm_count=0,
                calibrated_at_utc="2027-01-01T00:00:00Z",
            )
        with pytest.raises(ValueError):
            ColdStartPrior(
                tier="tier-fast",
                context_key="ctx-code",
                alpha=1.0,
                beta=1.0,
                expected_quality=0.5,
                prior_expected_cost_usd=0.01,
                effective_sample_weight=0.0,
                matched_arm_count=True,  # type: ignore[arg-type]
                calibrated_at_utc="2027-01-01T00:00:00Z",
            )


class TestSerialization:
    def test_historical_arm_summary_to_dict_is_json_safe_with_utc_z(self) -> None:
        summary = HistoricalArmSummary(
            arm_id="arm-alpha",
            tier="tier-fast",
            context_key="ctx-code",
            total_reward=15.0,
            sample_count=20,
            mean_unit_cost_usd=0.004,
        )
        payload = summary.to_dict()
        round_tripped = json.loads(json.dumps(payload))

        assert round_tripped["arm_id"] == "arm-alpha"
        assert round_tripped["tier"] == "tier-fast"
        assert round_tripped["context_key"] == "ctx-code"
        assert round_tripped["total_reward"] == 15.0
        assert round_tripped["sample_count"] == 20
        assert math.isclose(round_tripped["mean_reward"], 0.75, rel_tol=1e-12)
        assert math.isclose(round_tripped["mean_unit_cost_usd"], 0.004, rel_tol=1e-12)
        _assert_utc_z_timestamp(round_tripped["observed_at_utc"])

    def test_cold_start_prior_to_dict_is_json_safe_with_utc_z(self) -> None:
        prior = calibrate_cold_start_prior(
            [
                HistoricalArmSummary(
                    arm_id="arm-alpha",
                    tier="tier-fast",
                    context_key="ctx-code",
                    total_reward=8.0,
                    sample_count=10,
                    mean_unit_cost_usd=0.005,
                )
            ],
            tier="tier-fast",
            context_key="ctx-code",
        )
        payload = prior.to_dict()
        round_tripped = json.loads(json.dumps(payload))

        required_keys = {
            "tier",
            "context_key",
            "alpha",
            "beta",
            "expected_quality",
            "prior_expected_cost_usd",
            "effective_sample_weight",
            "matched_arm_count",
            "calibrated_at_utc",
        }
        assert required_keys.issubset(round_tripped.keys())
        assert round_tripped["matched_arm_count"] == 1
        assert math.isclose(round_tripped["expected_quality"], prior.expected_quality, rel_tol=1e-12)
        _assert_utc_z_timestamp(round_tripped["calibrated_at_utc"])


class TestGearCostFrontierWiring:
    def test_build_cold_start_gear_point_feeds_frontier_and_selection(self) -> None:
        history = [
            HistoricalArmSummary(
                arm_id="arm-fast",
                tier="tier-fast",
                context_key="ctx-code",
                total_reward=36.0,
                sample_count=40,
                mean_unit_cost_usd=0.004,
            ),
            HistoricalArmSummary(
                arm_id="arm-expensive-weak",
                tier="tier-weak",
                context_key="ctx-code",
                total_reward=12.0,
                sample_count=40,
                mean_unit_cost_usd=0.02,
            ),
            HistoricalArmSummary(
                arm_id="arm-premium",
                tier="tier-deep",
                context_key="ctx-code",
                total_reward=39.0,
                sample_count=40,
                mean_unit_cost_usd=0.03,
            ),
        ]

        fast_pt, fast_prior = build_cold_start_gear_point(
            "gear-fast",
            history,
            tier="tier-fast",
            context_key="ctx-code",
            latency_ms=120.0,
        )
        weak_pt, _ = build_cold_start_gear_point(
            "gear-weak",
            history,
            tier="tier-weak",
            context_key="ctx-code",
            latency_ms=250.0,
        )
        premium_pt, _ = build_cold_start_gear_point(
            "gear-deep",
            history,
            tier="tier-deep",
            context_key="ctx-code",
            latency_ms=400.0,
        )

        assert isinstance(fast_pt, GearCostPoint)
        assert isinstance(fast_prior, ColdStartPrior)
        assert math.isclose(fast_pt.unit_cost_usd, fast_prior.prior_expected_cost_usd, rel_tol=1e-12)
        assert math.isclose(fast_pt.quality_score, fast_prior.expected_quality, rel_tol=1e-12)
        assert fast_pt.latency_ms == 120.0
        assert fast_pt.sample_count == max(1, math.ceil(fast_prior.effective_sample_weight))
        assert fast_pt.observed_at_utc == fast_prior.calibrated_at_utc

        frontier_result = compute_pareto_gear_frontier([fast_pt, weak_pt, premium_pt])
        frontier_ids = {pt.gear_id for pt in frontier_result.frontier}
        dominated_ids = {pt.gear_id for pt in frontier_result.dominated}

        assert frontier_ids == {"gear-fast", "gear-deep"}
        assert dominated_ids == {"gear-weak"}
        assert "gear-weak" in frontier_result.pruned_reasons

        selected_min_q = select_frontier_gear(frontier_result, min_quality=0.65)
        assert selected_min_q is not None
        assert selected_min_q.gear_id == "gear-fast"

        selected_budget = select_frontier_gear(frontier_result, max_unit_cost_usd=0.05)
        assert selected_budget is not None
        assert selected_budget.gear_id == "gear-deep"

    def test_build_cold_start_gear_point_empty_history_uses_sample_count_one(self) -> None:
        point, prior = build_cold_start_gear_point(
            "gear-cold",
            [],
            tier="tier-unseen",
            context_key="ctx-unseen",
            default_unit_cost_usd=0.01,
        )
        assert prior.effective_sample_weight == 0.0
        assert point.sample_count == 1
        assert point.quality_score == 0.5
        assert point.unit_cost_usd == 0.01


class TestSourceHygiene:
    def test_calibrator_has_no_hardcoded_model_ids_or_invented_caps(self) -> None:
        source = CALIBRATOR_PATH.read_text(encoding="utf-8")

        model_id_pattern = re.compile(
            r"\b(?:gpt|claude|gemini|o1|o3|o4|llama|mistral|deepseek|qwen)-[a-z0-9._-]+\b",
            re.IGNORECASE,
        )
        assert model_id_pattern.findall(source) == []

        invented_cap_pattern = re.compile(
            r"\b(?:HARD_CAP_[A-Z0-9_]*|MAX_WORKERS|MAX_TABS|MAX_CONCURRENCY|MAX_PARALLEL|MAX_COST)\b"
        )
        assert invented_cap_pattern.findall(source) == []
