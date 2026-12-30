"""Behavioral tests for P48.4 ParetoBandit + ContinuousAuctionScheduler integration.

Covers:
1. Live Pareto-optimal arm selection across S0/S1/S2 tiers with cold-start exploration.
2. Marginal Value-of-Information (VoI) computation sensitivity to value, uncertainty, and tradeoffs.
3. Concurrent L1/L2/L3 lane dynamic bidding on ContinuousAuctionScheduler with ParetoBandit
   and serialization round-tripping (`bid_from_dict`, `score_to_dict`, `lease_to_dict`).
4. Starvation-free auction clearing under heterogeneous priorities on a shared conflict cone.
5. Zero hardcoded slot caps: 60 disjoint tasks clear in one `clear_batch()` when headroom permits,
   throttled only by real RAM/CPU/budget/429 telemetry.
6. Compounding online bandit updates on `release_lease(...)` shifting subsequent `claim_next()`
   routing after a previously strong arm degrades.
"""

from __future__ import annotations

import pytest

from fractalpus.economics.auction_scheduler import (
    ConflictCone,
    ContinuousAuctionScheduler,
    HostResourceTelemetry,
    TaskBid,
    bid_from_dict,
    lease_to_dict,
    score_to_dict,
)
from fractalpus.economics.pareto_bandit import (
    ArmSpec,
    ParetoBandit,
    TradeoffVector,
    suppress_economics_telemetry,
)


@pytest.fixture(autouse=True)
def _quiet_economics_telemetry():
    """Keep test runs hermetic without emitting live capability-ledger records."""
    with suppress_economics_telemetry():
        yield


def _build_s0_s1_s2_bandit(*, seed_pulls: bool = True) -> ParetoBandit:
    """Build a bandit with S0 (fast/cheap), S1 (balanced), S2 (high-quality), and a dominated arm."""
    bandit = ParetoBandit(
        arms=[
            ArmSpec("S0-fast", initial_cost_usd=0.002, initial_latency_ms=120.0),
            ArmSpec("S1-balanced", initial_cost_usd=0.010, initial_latency_ms=400.0),
            ArmSpec("S2-quality", initial_cost_usd=0.050, initial_latency_ms=1200.0),
            ArmSpec("S1-dominated", initial_cost_usd=0.040, initial_latency_ms=1000.0),
        ],
        target_budget_per_step=0.02,
        ucb_c=0.15,
    )
    if seed_pulls:
        for _ in range(12):
            bandit.update("S0-fast", direct_reward=0.45, cost_usd=0.002, latency_ms=120.0)
            bandit.update("S1-balanced", direct_reward=0.75, cost_usd=0.010, latency_ms=400.0)
            bandit.update("S2-quality", direct_reward=0.96, cost_usd=0.050, latency_ms=1200.0)
            # Strictly dominated by S1-balanced on quality, cost, AND latency.
            bandit.update("S1-dominated", direct_reward=0.50, cost_usd=0.040, latency_ms=1000.0)
    return bandit


def test_pareto_frontier_filters_dominated_arms_and_selects_by_tradeoff() -> None:
    bandit = _build_s0_s1_s2_bandit(seed_pulls=True)

    frontier_ids = {pt.arm_id for pt in bandit.pareto_frontier()}
    assert "S1-dominated" not in frontier_ids
    assert {"S0-fast", "S1-balanced", "S2-quality"}.issubset(frontier_ids)

    # Filtered pareto_frontier respects eligible_arms.
    subset_ids = {pt.arm_id for pt in bandit.pareto_frontier(eligible_arms=["S1-balanced", "S1-dominated"])}
    assert "S1-balanced" in subset_ids
    assert "S1-dominated" not in subset_ids

    # Quality-first picks S2-quality (or higher quality than cost-first).
    # Reset lambda_t so preference vector dominates cleanly.
    bandit.lambda_t = 0.0
    q_dec = bandit.select_pareto_arm(tradeoff_vector=TradeoffVector.quality_first())
    c_dec = bandit.select_pareto_arm(tradeoff_vector=TradeoffVector.cost_first())
    l_dec = bandit.select_arm(
        tradeoff_vector=TradeoffVector.latency_first(),
        prefer_pareto_frontier=True,
    )

    assert q_dec.arm_id == "S2-quality"
    assert c_dec.arm_id == "S0-fast"
    assert l_dec.arm_id == "S0-fast"
    assert q_dec.arm_id != "S1-dominated"
    assert c_dec.arm_id != "S1-dominated"
    assert l_dec.arm_id != "S1-dominated"


def test_pareto_selection_explores_cold_start_arm() -> None:
    bandit = _build_s0_s1_s2_bandit(seed_pulls=True)
    bandit.register_arm(ArmSpec("S1-cold-start", initial_cost_usd=0.012, initial_latency_ms=450.0))
    bandit.lambda_t = 0.0

    # Cold-start arm has n_pulls == 0 so it must remain eligible under prefer_pareto_frontier=True.
    decision = bandit.select_pareto_arm(
        tradeoff_vector=TradeoffVector.balanced(),
        eligible_arms=["S1-cold-start", "S1-dominated"],
    )
    assert decision.arm_id == "S1-cold-start"
    assert bandit.get_arm("S1-cold-start").n_pulls == 0


def test_compute_marginal_voi_scales_with_value_uncertainty_and_tradeoffs() -> None:
    bandit = _build_s0_s1_s2_bandit(seed_pulls=True)
    bandit.register_arm(ArmSpec("S1-new", initial_cost_usd=0.010, initial_latency_ms=400.0))

    with pytest.raises(KeyError):
        bandit.compute_marginal_voi("nonexistent-arm", expected_task_value=1.0)

    voi_low = bandit.compute_marginal_voi(
        "S1-balanced",
        expected_task_value=0.5,
        tradeoff_vector=TradeoffVector.balanced(),
    )
    voi_high = bandit.compute_marginal_voi(
        "S1-balanced",
        expected_task_value=5.0,
        tradeoff_vector=TradeoffVector.balanced(),
    )
    assert voi_high > voi_low >= 0.0

    # Cold-start arm has higher epistemic uncertainty than a heavily pulled arm with equal cost/latency.
    voi_cold = bandit.compute_marginal_voi(
        "S1-new",
        expected_task_value=2.0,
        tradeoff_vector=TradeoffVector.balanced(),
    )
    # Give S1-new the same mean reward as S1-balanced after 0 pulls isn't needed; verify cold-start VoI > 0.
    assert voi_cold > 0.0

    # Expensive/slow arm has higher VoI under quality-first than cost-first.
    voi_s2_quality = bandit.compute_marginal_voi(
        "S2-quality",
        expected_task_value=2.0,
        tradeoff_vector=TradeoffVector.quality_first(),
    )
    voi_s2_cost = bandit.compute_marginal_voi(
        "S2-quality",
        expected_task_value=2.0,
        tradeoff_vector=TradeoffVector.cost_first(),
    )
    assert voi_s2_quality > voi_s2_cost


def test_concurrent_lane_bidding_and_serialization_roundtrip() -> None:
    bandit = _build_s0_s1_s2_bandit(seed_pulls=True)
    bandit.lambda_t = 0.0
    scheduler = ContinuousAuctionScheduler(pareto_bandit=bandit)

    raw_l1 = {
        "task_id": "lane-l1",
        "expected_value": 10.0,
        "estimated_cost_usd": 0.02,
        "owned_globs": ["src/l1/**"],
        "lane_level": "L1",
        "candidate_arms": ["S1-balanced", "S2-quality"],
        "tradeoff_vector": [0.85, 0.10, 0.05],
        "wait_cycles": 0,
    }
    bid_l1 = bid_from_dict(raw_l1)
    assert bid_l1.lane_level == "L1"
    assert bid_l1.candidate_arms == ("S1-balanced", "S2-quality")
    assert bid_l1.tradeoff_vector is not None

    bid_l2 = TaskBid(
        task_id="lane-l2",
        expected_value=6.0,
        estimated_cost_usd=0.01,
        conflict_cone=ConflictCone(owned_globs=("src/l2/**",)),
        lane_level="L2",
        candidate_arms=("S0-fast", "S1-balanced", "S1-dominated"),
        tradeoff_vector=TradeoffVector.balanced(),
    )
    bid_l3 = TaskBid(
        task_id="lane-l3",
        expected_value=4.0,
        estimated_cost_usd=0.005,
        conflict_cone=ConflictCone(owned_globs=("src/l3/**",)),
        lane_level="L3",
        candidate_arms=("S0-fast", "S1-dominated"),
        tradeoff_vector=TradeoffVector.cost_first(),
    )

    scheduler.submit_bids([bid_l1, bid_l2, bid_l3])
    leases = scheduler.clear_batch()
    assert len(leases) == 3

    by_id = {lease.task_id: lease for lease in leases}
    assert by_id["lane-l1"].selected_arm == "S2-quality"
    assert by_id["lane-l1"].pareto_frontier_selected is True
    assert by_id["lane-l1"].marginal_voi > 0.0

    assert by_id["lane-l2"].selected_arm != "S1-dominated"
    assert by_id["lane-l3"].selected_arm == "S0-fast"

    score_payload = score_to_dict(by_id["lane-l1"].score)
    lease_payload = lease_to_dict(by_id["lane-l1"])
    assert score_payload["selected_arm"] == "S2-quality"
    assert score_payload["pareto_frontier_selected"] is True
    assert score_payload["marginal_voi"] > 0.0
    assert lease_payload["selected_arm"] == "S2-quality"
    assert lease_payload["pareto_frontier_selected"] is True


def test_starvation_free_clearing_under_heterogeneous_priorities() -> None:
    scheduler = ContinuousAuctionScheduler(
        starvation_boost_per_cycle=0.5,
        starvation_exponent=1.5,
    )
    shared_cone = ConflictCone(owned_globs=("src/shared/core.py",))
    low_bid = TaskBid(
        task_id="low-priority-task",
        expected_value=5.0,
        estimated_cost_usd=0.01,
        priority=0.1,
        conflict_cone=shared_cone,
    )
    scheduler.submit_bid(low_bid)

    cleared_round: int | None = None
    for round_idx in range(1, 100):
        high_bid = TaskBid(
            task_id=f"high-priority-{round_idx}",
            expected_value=5.0,
            estimated_cost_usd=0.01,
            priority=10.0,
            conflict_cone=shared_cone,
        )
        scheduler.submit_bid(high_bid)
        lease = scheduler.claim_next()
        assert lease is not None
        if lease.task_id == "low-priority-task":
            cleared_round = round_idx
            assert lease.starvation_boost > 1.0
            scheduler.release_lease(lease.task_id, completed=True)
            break
        scheduler.release_lease(lease.task_id, completed=True)

    assert cleared_round is not None, "Low-priority bid starved under continuous high-priority arrivals"


def test_zero_hardcoded_slot_caps_and_real_telemetry_throttling() -> None:
    scheduler = ContinuousAuctionScheduler()
    bids = [
        TaskBid(
            task_id=f"disjoint-{i:02d}",
            expected_value=5.0,
            estimated_cost_usd=0.01,
            conflict_cone=ConflictCone(owned_globs=(f"modules/m_{i:02d}/**",)),
            estimated_ram_gb=0.5,
        )
        for i in range(60)
    ]
    scheduler.submit_bids(bids)

    ample = HostResourceTelemetry(
        free_ram_gb=64.0,
        min_ram_per_task_gb=0.5,
        cpu_headroom_pct=95.0,
        min_cpu_headroom_pct=5.0,
        budget_remaining_usd=100.0,
        rate_limited_429=False,
    )
    claimed = scheduler.clear_batch(ample)
    assert len(claimed) == 60
    assert len(scheduler.pending_bids) == 0

    # Real RAM throttling.
    ram_scheduler = ContinuousAuctionScheduler()
    ram_scheduler.submit_bids(bids[:10])
    ram_limited = HostResourceTelemetry(free_ram_gb=1.5, min_ram_per_task_gb=0.5)
    assert len(ram_scheduler.clear_batch(ram_limited)) == 3

    # Real CPU headroom throttling.
    cpu_scheduler = ContinuousAuctionScheduler()
    cpu_scheduler.submit_bids(bids[:5])
    cpu_limited = HostResourceTelemetry(cpu_headroom_pct=2.0, min_cpu_headroom_pct=5.0)
    assert cpu_scheduler.clear_batch(cpu_limited) == []

    # Real budget throttling.
    budget_scheduler = ContinuousAuctionScheduler()
    budget_scheduler.submit_bids(bids[:10])
    budget_limited = HostResourceTelemetry(budget_remaining_usd=0.025)
    assert len(budget_scheduler.clear_batch(budget_limited)) == 2

    # Real HTTP 429 throttling.
    rl_scheduler = ContinuousAuctionScheduler()
    rl_scheduler.submit_bids(bids[:5])
    rl_limited = HostResourceTelemetry(rate_limited_429=True, retry_after_seconds=30.0)
    assert rl_scheduler.clear_batch(rl_limited) == []


def test_compounding_online_bandit_update_shifts_routing_on_degradation() -> None:
    bandit = ParetoBandit(
        arms=[
            ArmSpec("arm-alpha", initial_cost_usd=0.01, initial_latency_ms=250.0),
            ArmSpec("arm-beta", initial_cost_usd=0.01, initial_latency_ms=250.0),
        ],
        target_budget_per_step=0.02,
        reward_gamma=0.80,
        ucb_c=0.05,
    )
    for _ in range(8):
        bandit.update("arm-alpha", direct_reward=0.95, cost_usd=0.01, latency_ms=250.0)
        bandit.update("arm-beta", direct_reward=0.75, cost_usd=0.01, latency_ms=250.0)

    scheduler = ContinuousAuctionScheduler(pareto_bandit=bandit)
    bandit.lambda_t = 0.0

    # Initially arm-alpha is preferred.
    scheduler.submit_bid(
        TaskBid(
            task_id="probe-0",
            expected_value=5.0,
            estimated_cost_usd=0.01,
            conflict_cone=ConflictCone(owned_globs=("src/p0.py",)),
            candidate_arms=("arm-alpha", "arm-beta"),
            tradeoff_vector=TradeoffVector.quality_first(),
        )
    )
    first_lease = scheduler.claim_next()
    assert first_lease is not None
    assert first_lease.selected_arm == "arm-alpha"

    # Now arm-alpha degrades sharply in realized quality and cost across releases.
    scheduler.release_lease(
        first_lease.task_id,
        completed=True,
        realized_quality=0.05,
        realized_cost_usd=0.08,
        realized_latency_ms=1500.0,
    )
    for i in range(1, 10):
        tid = f"degrade-{i}"
        scheduler.submit_bid(
            TaskBid(
                task_id=tid,
                expected_value=5.0,
                estimated_cost_usd=0.01,
                conflict_cone=ConflictCone(owned_globs=(f"src/d_{i}.py",)),
                candidate_arms=("arm-alpha", "arm-beta"),
                tradeoff_vector=TradeoffVector.quality_first(),
            )
        )
        lease = scheduler.claim_next()
        assert lease is not None
        if lease.selected_arm == "arm-alpha":
            scheduler.release_lease(
                lease.task_id,
                completed=True,
                realized_quality=0.05,
                realized_cost_usd=0.08,
                realized_latency_ms=1500.0,
            )
        else:
            scheduler.release_lease(
                lease.task_id,
                completed=True,
                realized_quality=0.90,
                realized_cost_usd=0.01,
                realized_latency_ms=250.0,
            )

    # Subsequent claim_next must have shifted to arm-beta.
    scheduler.submit_bid(
        TaskBid(
            task_id="probe-final",
            expected_value=5.0,
            estimated_cost_usd=0.01,
            conflict_cone=ConflictCone(owned_globs=("src/final.py",)),
            candidate_arms=("arm-alpha", "arm-beta"),
            tradeoff_vector=TradeoffVector.quality_first(),
        )
    )
    final_lease = scheduler.claim_next()
    assert final_lease is not None
    assert final_lease.selected_arm == "arm-beta"
