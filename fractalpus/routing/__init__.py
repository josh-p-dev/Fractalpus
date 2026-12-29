"""Fractalpus routing package."""

from typing import TYPE_CHECKING, Any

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
    normalize_complexity_bucket,
)

if TYPE_CHECKING:
    from fractalpus.auto_transmission import select_transmission_gear_and_model


def __getattr__(name: str) -> Any:
    # Auto-transmission itself imports the bandit. Keep the public bus entrypoint lazy.
    if name == "select_transmission_gear_and_model":
        from fractalpus.auto_transmission import select_transmission_gear_and_model

        return select_transmission_gear_and_model
    raise AttributeError(name)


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
    "ContextualThompsonBandit",
    "GearPosterior",
    "SemanticRouteAdvisor",
    "SubscriptionArbitrageRouter",
    "SubstrateCapacitySignal",
    "estimate_hosted_jev_cost_usd",
    "infer_repo_stack",
    "normalize_complexity_bucket",
    "select_transmission_gear_and_model",
]
