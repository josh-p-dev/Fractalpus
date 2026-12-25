"""Fractalpus routing package."""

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

__all__ = [
    "BANDIT_GEARS",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_MODEL_ID",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "BanditContextKey",
    "BanditObservation",
    "BanditSelection",
    "ContextualThompsonBandit",
    "GearPosterior",
    "estimate_hosted_jev_cost_usd",
    "infer_repo_stack",
    "normalize_complexity_bucket",
]
