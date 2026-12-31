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

import math
from typing import Any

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


def _finite_nonneg(value: float | None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0.0:
        return None
    return parsed


def compute_arbitrage_receipt(
    *,
    substrate: str,
    actual_marginal_spend_usd: float | None,
    baseline_api_usd: float | None,
    is_subscription: bool | None = None,
    tokens_used: int = 0,
    latency_ms: float = 0.0,
) -> dict[str, Any]:
    """Build an honest subscription-vs-API arbitrage receipt.

    Separates actual marginal spend from estimated counterfactual savings.
    Never fabricates ``0.0`` savings when baseline or actual pricing data is
    missing or non-finite.
    """
    sub_id = str(substrate).strip() or "unknown"
    inferred_sub = (
        bool(is_subscription)
        if is_subscription is not None
        else sub_id in SUBSCRIPTION_SUBSTRATES
    )
    if sub_id == "blood_s0":
        billing_mode = "local_s0"
    elif inferred_sub:
        billing_mode = "subscription"
    else:
        billing_mode = "hosted_api"

    actual = _finite_nonneg(actual_marginal_spend_usd)
    baseline = _finite_nonneg(baseline_api_usd)

    invalid_actual = actual_marginal_spend_usd is not None and actual is None
    invalid_baseline = baseline_api_usd is not None and baseline is None

    if invalid_actual or invalid_baseline:
        pricing_status = "invalid"
        estimated_savings_usd: float | None = None
        savings_pct: float | None = None
    elif actual is None and baseline is None:
        pricing_status = "missing_both"
        estimated_savings_usd = None
        savings_pct = None
    elif actual is None:
        pricing_status = "missing_actual"
        estimated_savings_usd = None
        savings_pct = None
    elif baseline is None:
        pricing_status = "missing_baseline"
        estimated_savings_usd = None
        savings_pct = None
    else:
        pricing_status = "priced"
        estimated_savings_usd = round(baseline - actual, 6)
        savings_pct = (
            round((estimated_savings_usd / baseline) * 100.0, 2)
            if baseline > 0.0
            else None
        )

    safe_tokens = max(0, int(tokens_used)) if not isinstance(tokens_used, bool) else 0
    safe_latency = _finite_nonneg(latency_ms)

    return {
        "substrate": sub_id,
        "is_subscription": inferred_sub,
        "billing_mode": billing_mode,
        "pricing_status": pricing_status,
        "actual_marginal_spend_usd": round(actual, 6) if actual is not None else None,
        "baseline_api_usd": round(baseline, 6) if baseline is not None else None,
        "estimated_savings_usd": estimated_savings_usd,
        "savings_pct": savings_pct,
        "tokens_used": safe_tokens,
        "latency_ms": round(safe_latency, 3) if safe_latency is not None else None,
    }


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
    "compute_arbitrage_receipt",
]
