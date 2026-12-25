"""Behavioral tests for fractalpus.economics.pareto_bandit."""

from __future__ import annotations

import math
import random

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
)
from fractalpus.economics.pareto_bandit import (
    ArmSpec,
    JevSurrogateScorer,
    ParetoBandit,
    TraceStep,
    TradeoffVector,
    parse_tradeoff_vector,
    price_surrogate_call_usd,
    replay_nonstationary_trace,
)


def _build_nonstationary_shock_trace(
    *,
    n_steps: int = 500,
    seed: int = 2146,
    cold_start_step: int | None = None,
) -> list[TraceStep]:
    """Build a deterministic non-stationary trace with mid-run price & quality shocks."""
    rng = random.Random(seed)
    steps: list[TraceStep] = []

    for t in range(n_steps):
        # Regime 1 (0..199): arm_strong is expensive, arm_balanced is mid, arm_fast is cheap.
        # Regime 2 (200..349): price shock doubles arm_strong & arm_balanced costs.
        # Regime 3 (350..499): quality shock improves arm_fast & relaxes prices.
        if t < 200:
            base_rewards = {"arm_fast": 0.62, "arm_balanced": 0.80, "arm_strong": 0.92}
            base_costs = {"arm_fast": 0.004, "arm_balanced": 0.009, "arm_strong": 0.022}
            base_lat = {"arm_fast": 180.0, "arm_balanced": 450.0, "arm_strong": 1100.0}
        elif t < 350:
            base_rewards = {"arm_fast": 0.64, "arm_balanced": 0.78, "arm_strong": 0.90}
            base_costs = {"arm_fast": 0.005, "arm_balanced": 0.018, "arm_strong": 0.040}
            base_lat = {"arm_fast": 190.0, "arm_balanced": 500.0, "arm_strong": 1200.0}
        else:
            base_rewards = {"arm_fast": 0.76, "arm_balanced": 0.82, "arm_strong": 0.91}
            base_costs = {"arm_fast": 0.004, "arm_balanced": 0.010, "arm_strong": 0.024}
            base_lat = {"arm_fast": 170.0, "arm_balanced": 430.0, "arm_strong": 1050.0}

        reg_arms: tuple[ArmSpec, ...] = ()
        if cold_start_step is not None and t >= cold_start_step:
            base_rewards["arm_new"] = 0.87
            base_costs["arm_new"] = 0.007
            base_lat["arm_new"] = 320.0
            if t == cold_start_step:
                reg_arms = (
                    ArmSpec(
                        arm_id="arm_new",
                        initial_cost_usd=0.007,
                        initial_latency_ms=320.0,
                        warm_surrogate_score=0.86,
                    ),
                )

        rewards: dict[str, float] = {}
        surrogates: dict[str, float] = {}
        for arm_id, r in base_rewards.items():
            noisy_r = min(1.0, max(0.0, r + rng.gauss(0.0, 0.03)))
            rewards[arm_id] = noisy_r
            surrogates[arm_id] = min(1.0, max(0.0, noisy_r + rng.gauss(0.02, 0.03)))

        steps.append(
            TraceStep(
                rewards=rewards,
                costs_usd=base_costs,
                latencies_ms=base_lat,
                surrogates=surrogates,
                register_arms=reg_arms,
            )
        )
    return steps


def test_nonstationary_shock_budget_overshoot_and_latency() -> None:
    """Primal-dual pacing with geometric forgetting keeps overshoot <= +1.0% and latency < 15ms."""
    initial_arms = [
        ArmSpec("arm_fast", initial_cost_usd=0.004, initial_latency_ms=180.0),
        ArmSpec("arm_balanced", initial_cost_usd=0.009, initial_latency_ms=450.0),
        ArmSpec("arm_strong", initial_cost_usd=0.022, initial_latency_ms=1100.0),
    ]
    trace = _build_nonstationary_shock_trace(n_steps=500, seed=2146)
    summary = replay_nonstationary_trace(
        trace,
        initial_arms=initial_arms,
        target_budget_per_step=0.010,
        tradeoff_vector=TradeoffVector.balanced(),
    )

    assert summary.total_steps == 500
    assert summary.budget_overshoot_pct <= 1.0
    assert summary.avg_cpu_route_ms < 15.0
    assert summary.mean_reward > 0.65
    assert len(summary.pareto_frontier_points) >= 1


def test_cold_start_arm_onboarding_converges_within_150_steps() -> None:
    """Warm cold-start onboarding converges a newly registered arm in <= 150 steps."""
    initial_arms = [
        ArmSpec("arm_fast", initial_cost_usd=0.004, initial_latency_ms=180.0),
        ArmSpec("arm_balanced", initial_cost_usd=0.009, initial_latency_ms=450.0),
        ArmSpec("arm_strong", initial_cost_usd=0.022, initial_latency_ms=1100.0),
    ]
    trace = _build_nonstationary_shock_trace(n_steps=450, seed=99, cold_start_step=120)
    summary = replay_nonstationary_trace(
        trace,
        initial_arms=initial_arms,
        target_budget_per_step=0.010,
        tradeoff_vector=TradeoffVector.balanced(),
        cold_start_arm="arm_new",
    )

    assert 1 <= summary.cold_start_steps <= 150
    assert summary.arm_pull_counts["arm_new"] > 10
    assert summary.budget_overshoot_pct <= 1.0
    assert summary.avg_cpu_route_ms < 15.0


def test_adversarial_inverted_surrogate_triggers_safe_fallback() -> None:
    """Under surrogate = 1 - true_reward, correlation gating decays surrogate weight to fallback."""
    initial_arms = [
        ArmSpec("arm_fast", initial_cost_usd=0.004, initial_latency_ms=180.0),
        ArmSpec("arm_balanced", initial_cost_usd=0.008, initial_latency_ms=420.0),
        ArmSpec("arm_strong", initial_cost_usd=0.012, initial_latency_ms=800.0),
    ]
    rng = random.Random(42)
    trace: list[TraceStep] = []
    for _ in range(300):
        # Distinct true rewards so correlation is strongly negative when inverted.
        r_fast = min(1.0, max(0.0, 0.35 + rng.gauss(0.0, 0.04)))
        r_bal = min(1.0, max(0.0, 0.65 + rng.gauss(0.0, 0.04)))
        r_strong = min(1.0, max(0.0, 0.90 + rng.gauss(0.0, 0.04)))
        rewards = {"arm_fast": r_fast, "arm_balanced": r_bal, "arm_strong": r_strong}
        trace.append(
            TraceStep(
                rewards=rewards,
                costs_usd={"arm_fast": 0.004, "arm_balanced": 0.008, "arm_strong": 0.012},
                latencies_ms={"arm_fast": 180.0, "arm_balanced": 420.0, "arm_strong": 800.0},
                surrogates=dict(rewards),
            )
        )

    summary = replay_nonstationary_trace(
        trace,
        initial_arms=initial_arms,
        target_budget_per_step=0.015,
        tradeoff_vector=TradeoffVector.quality_first(),
        adversarial_invert_surrogate=True,
    )

    assert summary.surrogate_fallback_triggered is True
    # Quality must NOT collapse toward arm_fast (0.35); it should stay near arm_strong (0.90).
    assert summary.mean_reward > 0.78
    assert summary.arm_pull_counts["arm_strong"] > summary.arm_pull_counts["arm_fast"]


def test_tradeoff_vector_shifts_arm_selection_across_frontier() -> None:
    """BaRP TradeoffVector cleanly shifts selection across quality-first, cost-first, and latency-first."""
    arms = [
        ArmSpec("arm_fast", initial_cost_usd=0.008, initial_latency_ms=100.0),
        ArmSpec("arm_balanced", initial_cost_usd=0.002, initial_latency_ms=600.0),
        ArmSpec("arm_strong", initial_cost_usd=0.025, initial_latency_ms=1200.0),
    ]
    observations = {
        "arm_fast": (0.60, 0.008, 100.0),
        "arm_balanced": (0.62, 0.002, 600.0),
        "arm_strong": (0.96, 0.025, 1200.0),
    }

    def _run_with_vector(tv: TradeoffVector) -> str:
        bandit = ParetoBandit(arms=arms, target_budget_per_step=0.05, tradeoff_vector=tv)
        for _ in range(25):
            for arm_id, (r, c, lat) in observations.items():
                bandit.update(arm_id, direct_reward=r, cost_usd=c, latency_ms=lat)
        return bandit.select_arm(tradeoff_vector=tv).arm_id

    assert _run_with_vector(TradeoffVector.quality_first()) == "arm_strong"
    assert _run_with_vector(TradeoffVector.cost_first()) == "arm_balanced"
    assert _run_with_vector(TradeoffVector.latency_first()) == "arm_fast"

    parsed = parse_tradeoff_vector("2, 1, 1")
    assert math.isclose(parsed.w_quality, 0.5)
    assert math.isclose(parsed.w_cost, 0.25)
    assert math.isclose(parsed.w_latency, 0.25)

    with pytest.raises(ValueError):
        parse_tradeoff_vector("1,2")
    with pytest.raises(ValueError):
        parse_tradeoff_vector("0,0,0")
    with pytest.raises(ValueError):
        parse_tradeoff_vector("-1,2,1")


def test_surrogate_scorer_offline_fallback_and_ssot_pricing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Surrogate scorer falls back cleanly when JEV_API_KEY='' and prices via SSOT ledger rates."""
    monkeypatch.setenv("JEV_API_KEY", "")
    scorer = JevSurrogateScorer(use_live_jev=True, default_input_tokens=1000, default_output_tokens=200)
    assert scorer.is_live_available() is False

    res = scorer.score("arm_balanced", {"task": "unit_test"})
    assert res.source == "offline_proxy"
    assert res.endpoint == HOSTED_JEV_ENDPOINT
    assert 0.0 <= res.score <= 1.0

    expected_cost = (
        1000 * TYPESAFE_STD_2027_INPUT_USD_PER_1M / 1_000_000.0
        + 200 * TYPESAFE_STD_2027_OUTPUT_USD_PER_1M / 1_000_000.0
    )
    assert math.isclose(res.cost_usd, expected_cost, rel_tol=1e-9, abs_tol=1e-12)
    assert math.isclose(price_surrogate_call_usd(1000, 200), expected_cost, rel_tol=1e-9, abs_tol=1e-12)
