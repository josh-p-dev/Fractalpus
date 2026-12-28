"""Thin backward-compatible facade delegating to the unified ACTIVE engine in
``fractalpus.routing.thompson_bandit`` (W1-03b, #3091).

Legacy shadow-bandit code was ripped and unified into ``thompson_bandit.py`` +
``fractalpus.specialization.bai_racing``. Zero ``shadow_mode=True`` defaults.
"""

from __future__ import annotations

from fractalpus.routing.thompson_bandit import (
    ArmSpec,
    DEFAULT_ARMS,
    DiscountedLinUCB,
    HOSTED_JEV_PRICING_BASIS,
    HarnessKind,
    JEV_HOSTED_MODEL_ID,
    JEV_HOSTED_PROFILE,
    LagrangianBudgetDual,
    RoutingDecision,
    RoutingDecisionReceiptV1,
    RoutingEconomy,
    TierOutcomeLedgerEntryV1,
    build_config_driven_arms,
    emit_routing_decision_receipt,
    emit_tier_outcome_entry,
    estimate_jev_hosted_cost_usd,
    filter_allowed_arms,
)

__all__ = [
    "ArmSpec",
    "DEFAULT_ARMS",
    "DiscountedLinUCB",
    "HOSTED_JEV_PRICING_BASIS",
    "HarnessKind",
    "JEV_HOSTED_MODEL_ID",
    "JEV_HOSTED_PROFILE",
    "LagrangianBudgetDual",
    "RoutingDecision",
    "RoutingDecisionReceiptV1",
    "RoutingEconomy",
    "TierOutcomeLedgerEntryV1",
    "build_config_driven_arms",
    "emit_routing_decision_receipt",
    "emit_tier_outcome_entry",
    "estimate_jev_hosted_cost_usd",
    "filter_allowed_arms",
]
