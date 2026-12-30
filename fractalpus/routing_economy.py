"""Thin backward-compatible facade delegating to the unified ACTIVE engine in
``fractalpus.routing.thompson_bandit`` (W1-03b, #3091).

Legacy shadow-bandit code was ripped and unified into ``thompson_bandit.py`` +
``fractalpus.specialization.bai_racing``. Zero ``shadow_mode=True`` defaults.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.routing.thompson_bandit import (
    DEFAULT_ARMS,
    HOSTED_JEV_PRICING_BASIS,
    JEV_HOSTED_MODEL_ID,
    JEV_HOSTED_PROFILE,
    ArmSpec,
    DiscountedLinUCB,
    HarnessKind,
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


def record_routing_economy_outcome(
    ops_dir: Path | str | None = None,
    *,
    arm_id: str = "",
    model: str = "",
    tier: str = "",
    quality: float = 1.0,
    actual_usd: float = 0.0,
    context: Mapping[str, Any] | None = None,
    state_path: Path | str | None = None,
) -> dict[str, Any]:
    """Record a routing outcome in ``RoutingEconomy`` and persist state."""
    if state_path is not None and str(state_path).strip():
        target_path = Path(state_path)
    elif ops_dir is not None and str(ops_dir).strip():
        target_path = Path(ops_dir) / "routing_economy_state.json"
    else:
        env_ops_dir = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
        if env_ops_dir:
            target_path = Path(env_ops_dir) / "routing_economy_state.json"
        else:
            target_path = Path.cwd() / ".ops" / "routing_economy_state.json"

    economy = RoutingEconomy(state_path=target_path)

    resolved_arm_id = ""
    arm_id_clean = str(arm_id or "").strip()
    model_clean = str(model or "").strip()
    tier_clean = str(tier or "").strip().lower()

    if arm_id_clean and any(a.arm_id == arm_id_clean for a in economy.arms):
        resolved_arm_id = arm_id_clean
    elif model_clean:
        for a in economy.arms:
            if a.model_or_tool == model_clean:
                resolved_arm_id = a.arm_id
                break
    if not resolved_arm_id and tier_clean:
        for a in economy.arms:
            if tier_clean in a.arm_id.lower():
                resolved_arm_id = a.arm_id
                break
    if not resolved_arm_id:
        resolved_arm_id = economy.arms[0].arm_id

    economy.record_outcome(
        dict(context) if isinstance(context, Mapping) else {},
        resolved_arm_id,
        quality=float(quality),
        actual_usd=float(actual_usd),
    )
    economy.save(target_path)
    return {
        "recorded": True,
        "arm_id": resolved_arm_id,
        "n": int(economy._racer.arm_stats(resolved_arm_id)["n"]),
        "state_path": str(target_path),
    }


__all__ = [
    "DEFAULT_ARMS",
    "HOSTED_JEV_PRICING_BASIS",
    "JEV_HOSTED_MODEL_ID",
    "JEV_HOSTED_PROFILE",
    "ArmSpec",
    "DiscountedLinUCB",
    "HarnessKind",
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
    "record_routing_economy_outcome",
]
