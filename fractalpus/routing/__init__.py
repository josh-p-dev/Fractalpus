"""Fractalpus routing package with PEP 562 lazy attribute loading."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.auto_transmission import select_transmission_gear_and_model
    from fractalpus.routing.bandit_cells.complexity_bucket_leaf import (
        normalize_complexity_bucket,
    )
    from fractalpus.routing.canonical_router import (
        CanonicalRouter,
        CanonicalRouteRequest,
        CanonicalRouteResult,
        DefaultS0SubstrateLayer,
        S0SubstrateLayer,
        S1SemanticAdvisorLayer,
        S2BanditCreditLayer,
        build_default_router,
    )
    from fractalpus.routing.subscription_arbitrage import (
        DEFAULT_STATE_RELATIVE_PATH,
        OPENROUTER_FLOOR_INPUT_USD_PER_1M,
        OPENROUTER_FLOOR_MODEL_ID,
        OPENROUTER_FLOOR_OUTPUT_USD_PER_1M,
        OPENROUTER_PROVIDER_SORT,
        PRICING_TIERS,
        SUBSCRIPTION_SUBSTRATES,
        ArbitrageDecision,
        ArbitrageOutcome,
        ArbitrageTaskSignal,
        SemanticRouteAdvisor,
        SubscriptionArbitrageRouter,
        SubstrateCapacitySignal,
    )
    from fractalpus.routing.thompson_bandit import (
        BANDIT_GEARS,
        HOSTED_JEV_ENDPOINT,
        HOSTED_JEV_MODEL_ID,
        TYPESAFE_STD_2027_INPUT_USD_PER_1M,
        TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
        BanditContextKey,
        BanditObservation,
        BanditSelection,
        ContextualThompsonBandit,
        GearPosterior,
        estimate_hosted_jev_cost_usd,
        infer_repo_stack,
    )

_LAZY_EXPORTS: dict[str, str] = {
    # canonical_router
    "CanonicalRouter": "fractalpus.routing.canonical_router",
    "CanonicalRouteRequest": "fractalpus.routing.canonical_router",
    "CanonicalRouteResult": "fractalpus.routing.canonical_router",
    "DefaultS0SubstrateLayer": "fractalpus.routing.canonical_router",
    "S0SubstrateLayer": "fractalpus.routing.canonical_router",
    "S1SemanticAdvisorLayer": "fractalpus.routing.canonical_router",
    "S2BanditCreditLayer": "fractalpus.routing.canonical_router",
    "build_default_router": "fractalpus.routing.canonical_router",
    # subscription_arbitrage
    "DEFAULT_STATE_RELATIVE_PATH": "fractalpus.routing.subscription_arbitrage",
    "OPENROUTER_FLOOR_INPUT_USD_PER_1M": "fractalpus.routing.subscription_arbitrage",
    "OPENROUTER_FLOOR_MODEL_ID": "fractalpus.routing.subscription_arbitrage",
    "OPENROUTER_FLOOR_OUTPUT_USD_PER_1M": "fractalpus.routing.subscription_arbitrage",
    "OPENROUTER_PROVIDER_SORT": "fractalpus.routing.subscription_arbitrage",
    "PRICING_TIERS": "fractalpus.routing.subscription_arbitrage",
    "SUBSCRIPTION_SUBSTRATES": "fractalpus.routing.subscription_arbitrage",
    "ArbitrageDecision": "fractalpus.routing.subscription_arbitrage",
    "ArbitrageOutcome": "fractalpus.routing.subscription_arbitrage",
    "ArbitrageTaskSignal": "fractalpus.routing.subscription_arbitrage",
    "SemanticRouteAdvisor": "fractalpus.routing.subscription_arbitrage",
    "SubscriptionArbitrageRouter": "fractalpus.routing.subscription_arbitrage",
    "SubstrateCapacitySignal": "fractalpus.routing.subscription_arbitrage",
    # thompson_bandit
    "BANDIT_GEARS": "fractalpus.routing.thompson_bandit",
    "HOSTED_JEV_ENDPOINT": "fractalpus.routing.thompson_bandit",
    "HOSTED_JEV_MODEL_ID": "fractalpus.routing.thompson_bandit",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M": "fractalpus.routing.thompson_bandit",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M": "fractalpus.routing.thompson_bandit",
    "BanditContextKey": "fractalpus.routing.thompson_bandit",
    "BanditObservation": "fractalpus.routing.thompson_bandit",
    "BanditSelection": "fractalpus.routing.thompson_bandit",
    "ContextualThompsonBandit": "fractalpus.routing.thompson_bandit",
    "GearPosterior": "fractalpus.routing.thompson_bandit",
    "estimate_hosted_jev_cost_usd": "fractalpus.routing.thompson_bandit",
    "infer_repo_stack": "fractalpus.routing.thompson_bandit",
    # zero-cycle leaf
    "normalize_complexity_bucket": "fractalpus.routing.bandit_cells.complexity_bucket_leaf",
    # lazy cross-package entrypoint
    "select_transmission_gear_and_model": "fractalpus.auto_transmission",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "BANDIT_GEARS",
    "DEFAULT_STATE_RELATIVE_PATH",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_MODEL_ID",
    "OPENROUTER_FLOOR_INPUT_USD_PER_1M",
    "OPENROUTER_FLOOR_MODEL_ID",
    "OPENROUTER_FLOOR_OUTPUT_USD_PER_1M",
    "OPENROUTER_PROVIDER_SORT",
    "PRICING_TIERS",
    "SUBSCRIPTION_SUBSTRATES",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "ArbitrageDecision",
    "ArbitrageOutcome",
    "ArbitrageTaskSignal",
    "BanditContextKey",
    "BanditObservation",
    "BanditSelection",
    "CanonicalRouteRequest",
    "CanonicalRouteResult",
    "CanonicalRouter",
    "ContextualThompsonBandit",
    "DefaultS0SubstrateLayer",
    "GearPosterior",
    "S0SubstrateLayer",
    "S1SemanticAdvisorLayer",
    "S2BanditCreditLayer",
    "SemanticRouteAdvisor",
    "SubscriptionArbitrageRouter",
    "SubstrateCapacitySignal",
    "build_default_router",
    "estimate_hosted_jev_cost_usd",
    "infer_repo_stack",
    "normalize_complexity_bucket",
    "select_transmission_gear_and_model",
]
