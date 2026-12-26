"""Stdlib facade over ``scripts/gear_shifting.py`` with Thompson bandit routing."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus._paths import load_plugin_script
from fractalpus.routing.thompson_bandit import ContextualThompsonBandit

_impl = load_plugin_script("gear_shifting")

GEAR_ORDER = _impl.GEAR_ORDER
MODEL_TIERS = _impl.MODEL_TIERS
clamp_gear = _impl.clamp_gear
get_gears_catalog = _impl.get_gears_catalog
get_gear_order = _impl.get_gear_order
get_gear_state = _impl.get_gear_state
resolve_gear = _impl.resolve_gear
resolve_tier_range = _impl.resolve_tier_range
filter_models_for_tier = _impl.filter_models_for_tier
find_banned_substring = _impl.find_banned_substring
validate_gear_name = _impl.validate_gear_name
normalize_scope = _impl.normalize_scope
apply_gear_set = _impl.apply_gear_set


def resolve_gear_with_bandit(
    cfg: dict[str, Any] | None = None,
    *,
    slot: str | None = None,
    epic: str | int | None = None,
    path: str | None = None,
    requested_gear: str | None = None,
    override: bool = False,
    level: str = "worker",
    role: str = "worker",
    complexity_bucket: str = "medium",
    repo_stack: str = "unknown",
    bandit: ContextualThompsonBandit | None = None,
    ops_dir: str | Path | None = None,
    routing_ledger_path: str | Path | None = None,
    epistemic_uncertainty: float | None = None,
    seed: int | None = None,
    cost_weight: float = 1.0,
    latency_weight: float = 0.01,
) -> dict[str, Any]:
    """Resolve gear via ``resolve_gear`` and optionally refine with Thompson Sampling."""
    resolved = dict(
        resolve_gear(
            cfg,
            slot=slot,
            epic=epic,
            path=path,
            requested_gear=requested_gear,
            override=override,
        )
    )
    resolved["fanout_cap"] = None

    if requested_gear is not None or override:
        resolved["bandit"] = None
        return resolved

    active_bandit = bandit
    if active_bandit is None:
        if ops_dir is not None:
            active_bandit = ContextualThompsonBandit.from_ops_dir(ops_dir)
        else:
            active_bandit = ContextualThompsonBandit()

    if routing_ledger_path is not None:
        same_ledger = False
        if bandit is None and ops_dir is not None:
            ops_ledger = Path(ops_dir) / "routing_ledger.jsonl"
            try:
                same_ledger = Path(routing_ledger_path).resolve() == ops_ledger.resolve()
            except OSError:
                same_ledger = Path(routing_ledger_path) == ops_ledger
        if not same_ledger:
            active_bandit.ingest_routing_ledger(routing_ledger_path)

    min_gear = str(resolved.get("min_gear") or "eco")
    max_gear = str(resolved.get("max_gear") or "overdrive")
    bandit_sel = active_bandit.select(
        level=level,
        role=role,
        complexity_bucket=complexity_bucket,
        repo_stack=repo_stack,
        epistemic_uncertainty=epistemic_uncertainty,
        min_gear=min_gear,
        max_gear=max_gear,
        seed=seed,
        cost_weight=cost_weight,
        latency_weight=latency_weight,
        gear_order=get_gear_order(cfg),
        cfg=cfg,
    )

    if bandit_sel.has_empirical_evidence or bandit_sel.shifted_for_uncertainty:
        clamped = clamp_gear(bandit_sel.selected_gear, min_gear, max_gear, cfg=cfg)
        refined = dict(
            resolve_gear(
                cfg,
                slot=slot,
                epic=epic,
                path=path,
                requested_gear=clamped,
                override=False,
            )
        )
        refined["fanout_cap"] = None
        resolved = refined

    resolved["bandit"] = bandit_sel.to_dict()
    return resolved


__all__ = [
    "GEAR_ORDER",
    "MODEL_TIERS",
    "apply_gear_set",
    "clamp_gear",
    "filter_models_for_tier",
    "find_banned_substring",
    "get_gear_order",
    "get_gear_state",
    "get_gears_catalog",
    "normalize_scope",
    "resolve_gear",
    "resolve_gear_with_bandit",
    "resolve_tier_range",
    "validate_gear_name",
]
