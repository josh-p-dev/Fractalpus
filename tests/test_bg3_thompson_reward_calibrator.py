"""Behavioral tests for Thompson/Pareto reward calibrator and bandit wiring."""

from __future__ import annotations

from pathlib import Path

from fractalpus.routing.thompson_bandit import (
    BanditObservation,
    ContextualThompsonBandit,
)
from fractalpus.routing.thompson_reward_calibrator import (
    MergeOutcomeTelemetry,
    ThompsonRewardCalibrator,
)


def test_calibrator_updates_posteriors_and_rewards() -> None:
    cal = ThompsonRewardCalibrator()
    for _ in range(4):
        cal.record(
            MergeOutcomeTelemetry(
                arm="fast",
                passed=True,
                latency_s=10.0,
                cost_usd=0.05,
                merged=True,
            )
        )
    for _ in range(4):
        cal.record(
            MergeOutcomeTelemetry(
                arm="slow_expensive",
                passed=False,
                latency_s=180.0,
                cost_usd=2.50,
                merged=False,
            )
        )

    fast = cal.posterior("fast")
    slow = cal.posterior("slow_expensive")

    assert fast.observations == 4
    assert fast.merged_count == 4
    assert fast.pass_rate > slow.pass_rate
    assert fast.mean_latency_s < slow.mean_latency_s
    assert fast.mean_cost_per_merge_usd < slow.mean_cost_per_merge_usd
    assert fast.calibrated_reward > slow.calibrated_reward


def test_pareto_frontier_ranks_dominated_and_tradeoff_arms() -> None:
    cal = ThompsonRewardCalibrator()
    assert cal.pareto_frontier() == ()

    cal.record(MergeOutcomeTelemetry(arm="cheap_mid", passed=True, latency_s=20.0, cost_usd=0.10))
    cal.record(MergeOutcomeTelemetry(arm="cheap_mid", passed=False, latency_s=20.0, cost_usd=0.10))

    cal.record(MergeOutcomeTelemetry(arm="pricy_best", passed=True, latency_s=15.0, cost_usd=0.80))
    cal.record(MergeOutcomeTelemetry(arm="pricy_best", passed=True, latency_s=15.0, cost_usd=0.80))

    cal.record(MergeOutcomeTelemetry(arm="dominated", passed=False, latency_s=90.0, cost_usd=1.20))
    cal.record(MergeOutcomeTelemetry(arm="dominated", passed=False, latency_s=90.0, cost_usd=1.20))

    frontier = {snap.arm: snap for snap in cal.pareto_frontier()}
    assert frontier["cheap_mid"].pareto_optimal is True
    assert frontier["cheap_mid"].pareto_rank == 1
    assert frontier["pricy_best"].pareto_optimal is True
    assert frontier["pricy_best"].pareto_rank == 1
    assert frontier["dominated"].pareto_optimal is False
    assert frontier["dominated"].pareto_rank >= 2
    assert set(cal.pareto_optimal_arms()) == {"cheap_mid", "pricy_best"}


def test_atomic_persistence_round_trip(tmp_path: Path) -> None:
    state_path = tmp_path / "calibrator_state.json"
    cal = ThompsonRewardCalibrator(latency_weight=0.08, cost_weight=0.2)
    cal.record_many(
        [
            MergeOutcomeTelemetry(arm="gemini-helium-low", passed=True, latency_s=12.0, cost_usd=0.02),
            MergeOutcomeTelemetry(arm="gemini-helium-medium", passed=True, latency_s=35.0, cost_usd=0.25),
        ]
    )

    saved = cal.save(state_path)
    assert saved == state_path
    assert state_path.is_file()

    restored = ThompsonRewardCalibrator.load(state_path)
    assert restored.latency_weight == cal.latency_weight
    assert restored.cost_weight == cal.cost_weight
    assert restored.total_observations == 2
    assert restored.pareto_frontier() == cal.pareto_frontier()
    assert ThompsonRewardCalibrator.load_or_default(tmp_path / "missing.json").total_observations == 0


def test_thompson_bandit_live_calibrator_wiring(tmp_path: Path) -> None:
    bandit = ContextualThompsonBandit(seed=7)
    bandit.observe(
        BanditObservation(
            gear="eco",
            level="L2",
            role="builder",
            complexity_bucket="low",
            repo_stack="python",
            pass_at_1=True,
            cost_usd=0.04,
            latency_s=8.0,
        )
    )
    bandit.observe(
        BanditObservation(
            gear="high",
            level="L2",
            role="builder",
            complexity_bucket="low",
            repo_stack="python",
            pass_at_1=False,
            cost_usd=0.90,
            latency_s=120.0,
        )
    )

    assert bandit.calibrator.total_observations == 2
    frontier = {snap.arm: snap for snap in bandit.calibrated_pareto_frontier()}
    assert frontier["eco"].pareto_optimal is True
    assert frontier["high"].pareto_optimal is False

    selection = bandit.select(
        level="L2",
        role="builder",
        complexity_bucket="low",
        repo_stack="python",
    )
    assert selection.selected_gear

    state_file = tmp_path / "bandit_cal.json"
    bandit.save_calibrator_state(state_file)
    fresh = ContextualThompsonBandit(seed=7)
    fresh.load_calibrator_state(state_file)
    assert fresh.calibrator.total_observations == 2
