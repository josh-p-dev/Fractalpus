"""Intelligence-driven subscription arbitrage and quota-aware router.

Pure Python 3.10+ stdlib implementation composing ``ContextualThompsonBandit``
with real-time provider capacity/backpressure signals and optional semantic
intelligence advisors (hosted ``jev-1.16.0`` S1 or OpenRouter S2 ``:floor``).

Architectural invariants:
- Zero invented caps: no artificial worker, tab, token, or daily USD ceilings.
  OpenRouter ``:floor`` always routes with ``provider_sort="price"`` and
  ``daily_budget_usd=None``.
- Zero file-count / line-count org-decision rot: programs own facts/state
  (headroom, 429/Retry-After cooldowns, circuit state, latency, pricing,
  empirical posteriors) while intelligence owns task semantics.
- Hosted-Jev honesty: ``hosted_jev_s1`` is priced via
  ``estimate_hosted_jev_cost_usd`` (never zero-cost or local-only).

Implementation lives in ``fractalpus.routing.arbitrage_cells``.
"""

from __future__ import annotations

from fractalpus.routing.arbitrage_cells import (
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
