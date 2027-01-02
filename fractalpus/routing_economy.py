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

from fractalpus.routing.bandit_cells.economy_core import (
    DEFAULT_MIN_CALIBRATION_SAMPLES,
)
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
    quality: float | None = None,
    verified: bool | None = None,
    actual_usd: float = 0.0,
    context: Mapping[str, Any] | None = None,
    state_path: Path | str | None = None,
    config: Mapping[str, Any] | None = None,
    negative_ledger_path: Path | str | None = None,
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

    config_loader_mod: Any | None = None
    try:
        from fractalpus._paths import load_plugin_script

        config_loader_mod = load_plugin_script("config_loader")
    except Exception:  # noqa: BLE001
        config_loader_mod = None

    resolved_cfg: dict[str, Any] | None = None
    if isinstance(config, Mapping):
        resolved_cfg = dict(config)
    elif config_loader_mod is not None:
        cfg_cwd: Path | None = None
        if ops_dir is not None and str(ops_dir).strip():
            cfg_cwd = Path(ops_dir).parent
        elif target_path.parent.name == ".ops":
            cfg_cwd = target_path.parent.parent
        try:
            loaded = config_loader_mod.load_config(cfg_cwd)
            if isinstance(loaded, Mapping):
                resolved_cfg = dict(loaded)
        except Exception:  # noqa: BLE001
            resolved_cfg = None

    effective_neg_path: Path | None = None
    if negative_ledger_path is not None and str(negative_ledger_path).strip():
        effective_neg_path = Path(negative_ledger_path)
    else:
        default_neg = target_path.parent / "routing_negative_ledger.jsonl"
        if default_neg.is_file():
            effective_neg_path = default_neg

    economy = RoutingEconomy(
        state_path=target_path,
        config=resolved_cfg,
        negative_ledger_path=effective_neg_path,
    )

    resolved_arm_id = ""
    arm_id_clean = str(arm_id or "").strip()
    model_clean = str(model or "").strip()
    tier_clean = str(tier or "").strip().lower()

    model_candidates: list[str] = []
    if model_clean:
        model_candidates.append(model_clean.lower())
        if config_loader_mod is not None:
            try:
                resolved_model = str(
                    config_loader_mod.resolve_model_alias(model_clean, resolved_cfg) or ""
                ).strip()
                if resolved_model and resolved_model.lower() not in model_candidates:
                    model_candidates.append(resolved_model.lower())
            except Exception:  # noqa: BLE001, S110
                pass

    if arm_id_clean and any(a.arm_id == arm_id_clean for a in economy.arms):
        resolved_arm_id = arm_id_clean
    elif model_candidates:
        for a in economy.arms:
            if str(a.model_or_tool or "").strip().lower() in model_candidates:
                resolved_arm_id = a.arm_id
                break
        if not resolved_arm_id and config_loader_mod is not None:
            try:
                for a in economy.arms:
                    arm_resolved = str(
                        config_loader_mod.resolve_model_alias(a.model_or_tool, resolved_cfg) or ""
                    ).strip().lower()
                    if arm_resolved and arm_resolved in model_candidates:
                        resolved_arm_id = a.arm_id
                        break
            except Exception:  # noqa: BLE001, S110
                pass
    if not resolved_arm_id and tier_clean:
        for a in economy.arms:
            if tier_clean in a.arm_id.lower():
                resolved_arm_id = a.arm_id
                break
    if not resolved_arm_id:
        resolved_arm_id = economy.arms[0].arm_id

    neg_ingested = 0
    if negative_ledger_path is not None and str(negative_ledger_path).strip():
        neg_ingested = economy.ingest_negative_ledger(
            negative_ledger_path,
            default_arm_id=resolved_arm_id,
        )
    elif effective_neg_path is not None:
        economy.negative_ledger_path = str(effective_neg_path)

    outcome_ctx = dict(context) if isinstance(context, Mapping) else {}
    if outcome_ctx.get("role"):
        outcome_ctx["role"] = str(outcome_ctx["role"]).strip()
    if outcome_ctx.get("task_family"):
        outcome_ctx["task_family"] = str(outcome_ctx["task_family"]).strip()

    rec_res = economy.record_outcome(
        outcome_ctx,
        resolved_arm_id,
        quality=quality,
        verified=verified,
        actual_usd=float(actual_usd),
    )
    if rec_res.get("recorded") is not False or neg_ingested > 0:
        economy.save(target_path)
    if rec_res.get("recorded") is False:
        out: dict[str, Any] = {
            "recorded": False,
            "skipped_reason": str(rec_res.get("skipped_reason") or "not_recorded"),
            "arm_id": resolved_arm_id,
            "n": int(economy._racer.arm_stats(resolved_arm_id)["n"]),
            "state_path": str(target_path),
        }
        if negative_ledger_path is not None:
            out["negative_ledger_ingested"] = neg_ingested
        return out
    out = {
        "recorded": True,
        "arm_id": resolved_arm_id,
        "n": int(economy._racer.arm_stats(resolved_arm_id)["n"]),
        "state_path": str(target_path),
    }
    if negative_ledger_path is not None:
        out["negative_ledger_ingested"] = neg_ingested
    return out


__all__ = [
    "DEFAULT_ARMS",
    "DEFAULT_MIN_CALIBRATION_SAMPLES",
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
