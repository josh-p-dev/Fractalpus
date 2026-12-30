"""Default substrate capacity builders and marginal USD cost estimators."""

from __future__ import annotations

import os
from collections.abc import Mapping

from fractalpus.routing.arbitrage_cells.models import (
    OPENROUTER_FLOOR_INPUT_USD_PER_1M,
    OPENROUTER_FLOOR_MODEL_ID,
    OPENROUTER_FLOOR_OUTPUT_USD_PER_1M,
    OPENROUTER_PROVIDER_SORT,
    ArbitrageTaskSignal,
    SubstrateCapacitySignal,
)
from fractalpus.routing.thompson_bandit import (
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)


def build_default_capacities(
    env: Mapping[str, str] | None = None,
) -> list[SubstrateCapacitySignal]:
    """Build default capacity signals using real marginal pricing constants."""
    env_map = os.environ if env is None else env
    has_openrouter = bool(
        str(env_map.get("OPENROUTER_API_KEY", "")).strip()
        or str(env_map.get("FRACTALPUS_OPENROUTER_API_KEY", "")).strip()
    )
    has_jev = bool(
        str(env_map.get("JEV_API_KEY", "")).strip()
        or str(env_map.get("TYPESAFE_API_KEY", "")).strip()
    )
    return [
        SubstrateCapacitySignal(
            substrate_id="antigravity_bus",
            pricing_tier="subscription_zero_marginal",
            healthy=True,
            circuit_state="closed",
            quota_headroom_ratio=1.0,
            marginal_cost_per_1m_in_usd=0.0,
            marginal_cost_per_1m_out_usd=0.0,
            metadata={"seat_type": "frontier_subscription"},
        ),
        SubstrateCapacitySignal(
            substrate_id="codex_cli",
            pricing_tier="subscription_zero_marginal",
            healthy=True,
            circuit_state="closed",
            quota_headroom_ratio=1.0,
            marginal_cost_per_1m_in_usd=0.0,
            marginal_cost_per_1m_out_usd=0.0,
            metadata={"seat_type": "frontier_subscription", "cross_family_peer": True},
        ),
        SubstrateCapacitySignal(
            substrate_id="claude_code",
            pricing_tier="subscription_zero_marginal",
            healthy=True,
            circuit_state="closed",
            quota_headroom_ratio=1.0,
            marginal_cost_per_1m_in_usd=0.0,
            marginal_cost_per_1m_out_usd=0.0,
            metadata={"seat_type": "frontier_subscription"},
        ),
        SubstrateCapacitySignal(
            substrate_id="openrouter_floor",
            pricing_tier="openrouter_floor_s2",
            healthy=True,
            circuit_state="closed",
            quota_headroom_ratio=1.0,
            marginal_cost_per_1m_in_usd=OPENROUTER_FLOOR_INPUT_USD_PER_1M,
            marginal_cost_per_1m_out_usd=OPENROUTER_FLOOR_OUTPUT_USD_PER_1M,
            provider_sort=OPENROUTER_PROVIDER_SORT,
            metadata={
                "model_id": OPENROUTER_FLOOR_MODEL_ID,
                "api_key_detected": has_openrouter,
                "daily_budget_usd": None,
            },
        ),
        SubstrateCapacitySignal(
            substrate_id="hosted_jev_s1",
            pricing_tier="hosted_jev_s1",
            healthy=True,
            circuit_state="closed",
            quota_headroom_ratio=1.0,
            marginal_cost_per_1m_in_usd=TYPESAFE_STD_2027_INPUT_USD_PER_1M,
            marginal_cost_per_1m_out_usd=TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
            metadata={
                "model_id": HOSTED_JEV_MODEL_ID,
                "hosted_execution": True,
                "api_key_detected": has_jev,
            },
        ),
        SubstrateCapacitySignal(
            substrate_id="sovereign_standalone",
            pricing_tier="local_standalone",
            healthy=True,
            circuit_state="closed",
            quota_headroom_ratio=1.0,
            marginal_cost_per_1m_in_usd=0.0,
            marginal_cost_per_1m_out_usd=0.0,
            metadata={"fallback_only": True},
        ),
    ]


def estimate_task_marginal_usd(
    task: ArbitrageTaskSignal,
    capacity: SubstrateCapacitySignal,
) -> float:
    """Estimate marginal USD cost for *task* on *capacity* with hosted-Jev honesty."""
    in_tokens = max(0, int(task.estimated_input_tokens))
    out_tokens = max(0, int(task.estimated_output_tokens))
    if capacity.substrate_id == "hosted_jev_s1" or capacity.pricing_tier == "hosted_jev_s1":
        return float(
            estimate_hosted_jev_cost_usd(
                input_tokens=in_tokens,
                output_tokens=out_tokens,
            )
        )
    in_cost = (in_tokens / 1_000_000.0) * capacity.marginal_cost_per_1m_in_usd
    out_cost = (out_tokens / 1_000_000.0) * capacity.marginal_cost_per_1m_out_usd
    return round(max(0.0, in_cost + out_cost), 8)


__all__ = [
    "build_default_capacities",
    "estimate_task_marginal_usd",
]
