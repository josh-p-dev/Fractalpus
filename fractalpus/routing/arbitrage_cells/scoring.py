"""Semantic substrate scoring, failover ordering, and rationale builders."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from fractalpus.routing.arbitrage_cells.models import (
    OPENROUTER_FLOOR_MODEL_ID,
    OPENROUTER_PROVIDER_SORT,
    SUBSCRIPTION_SUBSTRATES,
    ArbitrageTaskSignal,
    SubstrateCapacitySignal,
    _SubstratePosterior,
)
from fractalpus.routing.thompson_bandit import HOSTED_JEV_MODEL_ID


def compute_base_score(
    task: ArbitrageTaskSignal,
    cap: SubstrateCapacitySignal,
    *,
    degraded: bool,
    posterior: _SubstratePosterior,
) -> float:
    """Compute semantic utility + reliability + headroom score for one substrate."""
    sid = cap.substrate_id
    sem = str(task.semantic_class or "general_engineering").strip().lower()
    headroom = cap.quota_headroom_ratio

    # Base semantic fit (intelligence-driven task semantics, zero file-count heuristics).
    score = 0.40

    if task.requires_calibrated_s1_gate or sem == "calibrated_s1_gate":
        if sid == "hosted_jev_s1":
            score = 1.25
        elif sid == "openrouter_floor":
            score = 0.65
        elif sid in SUBSCRIPTION_SUBSTRATES:
            score = 0.55
        elif sid == "sovereign_standalone":
            score = 0.15
    elif task.high_fanout_micro_minds or sem == "micro_mind_fanout":
        if sid == "openrouter_floor":
            score = 1.20
        elif sid == "hosted_jev_s1":
            score = 0.60
        elif sid in SUBSCRIPTION_SUBSTRATES:
            score = 0.50
        elif sid == "sovereign_standalone":
            score = 0.15
    elif task.requires_cross_family_peer or sem == "peer_redteam_audit":
        if sid == "codex_cli":
            score = 1.25
        elif sid == "claude_code":
            score = 0.95
        elif sid == "antigravity_bus":
            score = 0.85
        elif sid == "openrouter_floor":
            score = 0.78
        elif sid == "hosted_jev_s1":
            score = 0.45
        elif sid == "sovereign_standalone":
            score = 0.15
    elif sem == "local_deterministic":
        if sid == "sovereign_standalone":
            score = 1.15
        elif sid == "openrouter_floor":
            score = 0.60
        else:
            score = 0.45
    else:
        # Default: exploit zero-marginal-cost frontier subscriptions when healthy.
        if sid == "antigravity_bus":
            score = 1.10 if task.requires_deep_agentic_session else 1.05
        elif sid == "codex_cli":
            score = 1.00
        elif sid == "claude_code":
            score = 0.96
        elif sid == "openrouter_floor":
            score = 0.84
        elif sid == "hosted_jev_s1":
            score = 0.48
        elif sid == "sovereign_standalone":
            score = 0.15

    # Empirical reliability adjustment from Beta posterior.
    score += 0.35 * (posterior.mean_success - 0.75)

    # Dynamic quota headroom shaping for subscription seats.
    if sid in SUBSCRIPTION_SUBSTRATES:
        if headroom < 0.20:
            score -= 0.70 * (1.0 - headroom / 0.20) + 0.30
        elif headroom < 0.50:
            score -= 0.25 * (1.0 - headroom)
        else:
            score += 0.05 * headroom

    # Half-open circuit gets mild caution penalty; degraded gets strong demotion.
    if str(cap.circuit_state).strip().lower() == "half_open":
        score -= 0.25
    if degraded:
        score -= 2.50

    # Mild latency tie-breaker when observed.
    if cap.observed_latency_ms is not None and cap.observed_latency_ms > 0.0:
        score -= min(0.15, cap.observed_latency_ms / 60_000.0)

    return score


def order_capacities(
    caps: Sequence[SubstrateCapacitySignal],
    scored: Mapping[str, float],
    *,
    is_degraded_fn: Callable[[SubstrateCapacitySignal], bool],
) -> list[SubstrateCapacitySignal]:
    """Order candidate substrates by health, score, headroom, and safe fallback."""
    ordered = sorted(
        caps,
        key=lambda c: (
            not is_degraded_fn(c),
            scored[c.substrate_id],
            c.quota_headroom_ratio,
        ),
        reverse=True,
    )

    # If every remote substrate is degraded, ensure sovereign_standalone is first.
    if all(is_degraded_fn(c) for c in ordered if c.substrate_id != "sovereign_standalone"):
        standalone = [c for c in ordered if c.substrate_id == "sovereign_standalone"]
        others = [c for c in ordered if c.substrate_id != "sovereign_standalone"]
        if standalone:
            ordered = standalone + others

    return ordered


def build_rationale(
    *,
    task: ArbitrageTaskSignal,
    selected: SubstrateCapacitySignal,
    intelligence_source: str,
    est_usd: float,
) -> str:
    """Format an honest human-readable routing rationale string."""
    if intelligence_source == "semantic_advisor":
        return (
            f"SemanticRouteAdvisor selected {selected.substrate_id} "
            f"({selected.pricing_tier}, est_marginal_usd={est_usd:.6f})."
        )
    if selected.substrate_id == "hosted_jev_s1":
        return (
            f"Routed calibrated S1 gate to {HOSTED_JEV_MODEL_ID} "
            f"(hosted pricing est_marginal_usd={est_usd:.6f})."
        )
    if selected.substrate_id == "openrouter_floor":
        return (
            f"Arbitraged to {OPENROUTER_FLOOR_MODEL_ID} with "
            f"provider_sort={OPENROUTER_PROVIDER_SORT!r} (uncapped, "
            f"est_marginal_usd={est_usd:.6f})."
        )
    if selected.substrate_id == "sovereign_standalone":
        return (
            "All remote substrates degraded or local deterministic task; "
            "degraded safely to sovereign_standalone."
        )
    return (
        f"Selected zero-marginal subscription seat {selected.substrate_id} "
        f"(headroom={selected.quota_headroom_ratio:.2f}, semantic_class={task.semantic_class})."
    )


__all__ = [
    "build_rationale",
    "compute_base_score",
    "order_capacities",
]
