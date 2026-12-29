"""Behavioral tests for SubscriptionArbitrageRouter (Epic #4079 / Ticket #4126)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from fractalpus.routing import (
    OPENROUTER_FLOOR_MODEL_ID,
    OPENROUTER_PROVIDER_SORT,
    ArbitrageDecision,
    ArbitrageOutcome,
    ArbitrageTaskSignal,
    SemanticRouteAdvisor,
    SubscriptionArbitrageRouter,
    SubstrateCapacitySignal,
    estimate_hosted_jev_cost_usd,
)


class _MutableClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FixedSemanticAdvisor:
    def __init__(self, scores: Mapping[str, float]) -> None:
        self._scores = dict(scores)

    def score_substrates(
        self,
        task: ArbitrageTaskSignal,
        capacities: Sequence[SubstrateCapacitySignal],
    ) -> Mapping[str, float] | None:
        return dict(self._scores)


def test_healthy_subscription_seats_preferred_at_zero_marginal_cost() -> None:
    router = SubscriptionArbitrageRouter()
    deep_task = ArbitrageTaskSignal(
        task_id="task-deep-arch",
        semantic_class="deep_architecture",
        requires_deep_agentic_session=True,
        estimated_input_tokens=12_000,
        estimated_output_tokens=4_000,
    )
    decision = router.route(deep_task)
    assert isinstance(decision, ArbitrageDecision)
    assert decision.selected_substrate == "antigravity_bus"
    assert decision.pricing_tier == "subscription_zero_marginal"
    assert decision.estimated_marginal_usd == 0.0
    assert decision.daily_budget_usd is None
    assert decision.intelligence_source == "thompson_bandit_arbitrage"

    peer_task = ArbitrageTaskSignal(
        task_id="task-peer-audit",
        semantic_class="peer_redteam_audit",
        requires_cross_family_peer=True,
    )
    peer_decision = router.route(peer_task)
    assert peer_decision.selected_substrate == "codex_cli"
    assert peer_decision.estimated_marginal_usd == 0.0


def test_rate_limit_and_low_headroom_arbitrage_to_openrouter_floor_then_recover() -> None:
    clock = _MutableClock(1000.0)
    router = SubscriptionArbitrageRouter(clock=clock)
    task = ArbitrageTaskSignal(
        task_id="task-burst",
        semantic_class="general_engineering",
        estimated_input_tokens=10_000,
        estimated_output_tokens=2_000,
    )

    # All subscription seats hit 429 / low headroom -> shift immediately to openrouter_floor.
    exhausted_caps = [
        SubstrateCapacitySignal(
            substrate_id="antigravity_bus",
            pricing_tier="subscription_zero_marginal",
            quota_headroom_ratio=0.02,
            retry_after_seconds=60.0,
        ),
        SubstrateCapacitySignal(
            substrate_id="codex_cli",
            pricing_tier="subscription_zero_marginal",
            quota_headroom_ratio=0.05,
        ),
        SubstrateCapacitySignal(
            substrate_id="claude_code",
            pricing_tier="subscription_zero_marginal",
            quota_headroom_ratio=0.01,
        ),
        SubstrateCapacitySignal(
            substrate_id="openrouter_floor",
            pricing_tier="openrouter_floor_s2",
            marginal_cost_per_1m_in_usd=0.02,
            marginal_cost_per_1m_out_usd=0.10,
            provider_sort=OPENROUTER_PROVIDER_SORT,
        ),
        SubstrateCapacitySignal(
            substrate_id="sovereign_standalone",
            pricing_tier="local_standalone",
        ),
    ]
    shifted = router.route(task, exhausted_caps)
    assert shifted.selected_substrate == "openrouter_floor"
    assert shifted.openrouter_provider_sort == "price"
    assert shifted.daily_budget_usd is None
    assert shifted.estimated_marginal_usd > 0.0

    # Record a 429 outcome on antigravity_bus, then verify cooldown demotes it until clock advances.
    fresh_caps = router.build_default_capacities()
    initial = router.route(task, fresh_caps)
    assert initial.selected_substrate == "antigravity_bus"

    router.record_outcome(
        initial,
        ArbitrageOutcome(
            decision_id=initial.decision_id,
            substrate_id="antigravity_bus",
            success=False,
            latency_ms=420.0,
            rate_limited=True,
            retry_after_seconds=45.0,
        ),
    )
    during_cooldown = router.route(task, fresh_caps)
    assert during_cooldown.selected_substrate != "antigravity_bus"

    clock.advance(46.0)
    # After cooldown expires and a positive outcome restores confidence, antigravity_bus is eligible again.
    recovered_caps = [
        cap for cap in fresh_caps if cap.substrate_id in {"antigravity_bus", "sovereign_standalone"}
    ]
    recovered = router.route(task, recovered_caps)
    assert recovered.selected_substrate == "antigravity_bus"


def test_micro_mind_fanout_routes_to_uncapped_openrouter_floor() -> None:
    router = SubscriptionArbitrageRouter()
    fanout_task = ArbitrageTaskSignal(
        task_id="task-micro-fanout",
        semantic_class="micro_mind_fanout",
        high_fanout_micro_minds=True,
        estimated_input_tokens=500_000,
        estimated_output_tokens=100_000,
    )
    decision = router.route(fanout_task)
    assert decision.selected_substrate == "openrouter_floor"
    assert decision.openrouter_provider_sort == "price"
    assert decision.daily_budget_usd is None
    assert OPENROUTER_FLOOR_MODEL_ID in decision.rationale


def test_calibrated_s1_gate_routes_to_hosted_jev_with_honest_pricing() -> None:
    router = SubscriptionArbitrageRouter()
    gate_task = ArbitrageTaskSignal(
        task_id="task-jev-gate",
        semantic_class="calibrated_s1_gate",
        requires_calibrated_s1_gate=True,
        estimated_input_tokens=20_000,
        estimated_output_tokens=2_000,
    )
    decision = router.route(gate_task)
    expected_usd = estimate_hosted_jev_cost_usd(input_tokens=20_000, output_tokens=2_000)
    assert decision.selected_substrate == "hosted_jev_s1"
    assert decision.pricing_tier == "hosted_jev_s1"
    assert decision.estimated_marginal_usd > 0.0
    assert abs(decision.estimated_marginal_usd - expected_usd) < 1e-9


def test_semantic_route_advisor_overrides_selection() -> None:
    router = SubscriptionArbitrageRouter()
    advisor = _FixedSemanticAdvisor(
        {
            "antigravity_bus": 0.40,
            "codex_cli": 0.50,
            "claude_code": 1.80,
            "openrouter_floor": 0.70,
            "hosted_jev_s1": 0.20,
            "sovereign_standalone": 0.10,
        }
    )
    assert isinstance(advisor, SemanticRouteAdvisor)
    task = ArbitrageTaskSignal(task_id="task-advisor-override")
    decision = router.route(task, advisor=advisor)
    assert decision.selected_substrate == "claude_code"
    assert decision.intelligence_source == "semantic_advisor"


def test_empirical_outcome_learning_and_state_persistence(tmp_path: Path) -> None:
    clock = _MutableClock(5000.0)
    router = SubscriptionArbitrageRouter(clock=clock)
    task = ArbitrageTaskSignal(task_id="task-learn", semantic_class="general_engineering")
    caps = router.build_default_capacities()

    first = router.route(task, caps)
    assert first.selected_substrate == "antigravity_bus"

    for _ in range(6):
        router.record_outcome(
            first,
            ArbitrageOutcome(
                decision_id=first.decision_id,
                substrate_id="antigravity_bus",
                success=False,
                latency_ms=1200.0,
                quality_score=0.0,
            ),
        )

    shifted = router.route(task, caps)
    assert shifted.selected_substrate != "antigravity_bus"

    state_file = tmp_path / "arbitrage_router_state.json"
    router.save_state(state_file)
    assert state_file.is_file()

    restored = SubscriptionArbitrageRouter(clock=clock)
    restored.load_state(state_file)
    after_reload = restored.route(task, caps)
    assert after_reload.selected_substrate == shifted.selected_substrate
    assert restored.snapshot_state()["daily_budget_usd"] is None


def test_total_remote_degradation_falls_back_to_sovereign_standalone() -> None:
    router = SubscriptionArbitrageRouter()
    degraded_caps = [
        SubstrateCapacitySignal(
            substrate_id="antigravity_bus",
            pricing_tier="subscription_zero_marginal",
            healthy=False,
            circuit_state="open",
        ),
        SubstrateCapacitySignal(
            substrate_id="codex_cli",
            pricing_tier="subscription_zero_marginal",
            healthy=False,
            circuit_state="open",
        ),
        SubstrateCapacitySignal(
            substrate_id="openrouter_floor",
            pricing_tier="openrouter_floor_s2",
            healthy=False,
            circuit_state="open",
            provider_sort="price",
        ),
        SubstrateCapacitySignal(
            substrate_id="hosted_jev_s1",
            pricing_tier="hosted_jev_s1",
            healthy=False,
            circuit_state="open",
        ),
        SubstrateCapacitySignal(
            substrate_id="sovereign_standalone",
            pricing_tier="local_standalone",
            healthy=True,
            circuit_state="closed",
        ),
    ]
    decision = router.route(ArbitrageTaskSignal(task_id="task-offline"), degraded_caps)
    assert decision.selected_substrate == "sovereign_standalone"
    assert decision.pricing_tier == "local_standalone"
    assert decision.fallback_chain[0] == "sovereign_standalone"


def test_zero_invented_caps_high_volume_routing() -> None:
    router = SubscriptionArbitrageRouter()
    huge_task = ArbitrageTaskSignal(
        task_id="task-massive-volume",
        semantic_class="micro_mind_fanout",
        high_fanout_micro_minds=True,
        estimated_input_tokens=50_000_000,
        estimated_output_tokens=10_000_000,
    )
    decision = router.route(huge_task)
    assert decision.selected_substrate == "openrouter_floor"
    assert decision.daily_budget_usd is None
    assert decision.openrouter_provider_sort == "price"
    assert decision.to_dict()["daily_budget_usd"] is None
