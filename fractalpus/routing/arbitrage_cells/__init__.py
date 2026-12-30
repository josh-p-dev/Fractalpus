"""Decomposed cells for intelligence-driven subscription arbitrage routing."""

from __future__ import annotations

from fractalpus.routing.arbitrage_cells.models import (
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
    SubstrateCapacitySignal,
)
from fractalpus.routing.arbitrage_cells.router import SubscriptionArbitrageRouter

__all__ = [
    "DEFAULT_STATE_RELATIVE_PATH",
    "OPENROUTER_FLOOR_INPUT_USD_PER_1M",
    "OPENROUTER_FLOOR_MODEL_ID",
    "OPENROUTER_FLOOR_OUTPUT_USD_PER_1M",
    "OPENROUTER_PROVIDER_SORT",
    "PRICING_TIERS",
    "SUBSCRIPTION_SUBSTRATES",
    "ArbitrageDecision",
    "ArbitrageOutcome",
    "ArbitrageTaskSignal",
    "SemanticRouteAdvisor",
    "SubscriptionArbitrageRouter",
    "SubstrateCapacitySignal",
]
