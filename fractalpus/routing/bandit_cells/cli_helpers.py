"""CLI and ledger helper functions for the routing bandit."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.routing.bandit_cells.economy_models import (
    _TIER_COST_RANK,
    DEFAULT_LEDGER_REL,
    DEFAULT_TIER_MODELS,
    VALID_TIERS,
    _extract_banned_policy,
    _locked_append_jsonl,
)
from fractalpus.routing.bandit_cells.ledger import _read_jsonl


def resolve_tier_model(tier: str, config: Mapping[str, Any] | None = None) -> str:
    norm = str(tier or "worker").strip().lower()
    if isinstance(config, Mapping):
        for key in ("models", "tier_models"):
            sub = config.get(key)
            if isinstance(sub, Mapping) and isinstance(sub.get(norm), str) and sub[norm].strip():
                return sub[norm].strip()
        if isinstance(config.get(norm), str) and config[norm].strip():
            return config[norm].strip()
    return DEFAULT_TIER_MODELS.get(norm, DEFAULT_TIER_MODELS["worker"])


def record_outcome(
    ledger_path: str | Path | None,
    *,
    task_features: Mapping[str, Any] | None = None,
    model_tier: str = "worker",
    pass_first_try: bool = True,
    steps: int = 0,
    token_estimate: int = 0,
    issue: str = "",
    wave: str = "",
    notes: str = "",
) -> dict[str, Any]:
    target = Path(ledger_path) if ledger_path is not None else Path(DEFAULT_LEDGER_REL)
    row = {
        "schema": "routing_outcome_v1",
        "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model_tier": str(model_tier).strip().lower(),
        "pass_first_try": bool(pass_first_try),
        "steps": max(0, int(steps)),
        "token_estimate": max(0, int(token_estimate)),
        "task_features": dict(task_features or {}),
        "issue": str(issue or ""),
        "wave": str(wave or ""),
        "notes": str(notes or ""),
    }
    _locked_append_jsonl(target, row)
    return row


def recommend_tier(
    ledger_path: str | Path | None,
    task_features: Mapping[str, Any] | None = None,
    *,
    min_samples: int = 3,
    default_tier: str = "worker",
    shadow_mode: bool | None = None,
    config: Mapping[str, Any] | None = None,
    is_child: bool = True,
    **_: Any,
) -> dict[str, Any]:
    """ACTIVE-by-default tier recommendation backed by unified bandit & fail-closed ban checks."""
    _ = task_features
    eff_shadow = False
    if shadow_mode is not None:
        eff_shadow = bool(shadow_mode)
    elif isinstance(config, Mapping):
        for sec in ("adaptive_routing", "routing", "routing_economy"):
            sub = config.get(sec)
            if isinstance(sub, Mapping):
                mode = str(sub.get("mode") or "").strip().lower()
                if mode in {"shadow", "off"}:
                    eff_shadow = True
                    break

    banned, allows = _extract_banned_policy(config, is_child=is_child)
    rows = _read_jsonl(Path(ledger_path) if ledger_path is not None else Path(DEFAULT_LEDGER_REL))
    counts: dict[str, list[int]] = {t: [0, 0] for t in VALID_TIERS}
    for r in rows:
        t = str(r.get("model_tier") or "").strip().lower()
        if t in counts:
            counts[t][0] += 1
            if bool(r.get("pass_first_try", False)):
                counts[t][1] += 1

    tier_scores: dict[str, dict[str, Any]] = {}
    eligible_tiers: list[str] = []
    for t in VALID_TIERS:
        model = resolve_tier_model(t, config)
        m_low = model.lower()
        overridden = any(ov and (ov == m_low or ov in m_low) for ov in allows)
        is_banned = (not overridden) and any(sub and sub in m_low for sub in banned)
        n_obs, n_pass = counts[t]
        post = (n_pass + 1.0) / (n_obs + 2.0)
        tier_scores[t] = {
            "model": model,
            "samples": n_obs,
            "posterior_mean": round(post, 6),
            "eligible": not is_banned,
        }
        if not is_banned:
            eligible_tiers.append(t)

    if not eligible_tiers:
        raise ValueError("All routing tiers are blocked by banned_models policy")

    sampled_eligible = [t for t in eligible_tiers if counts[t][0] >= max(1, int(min_samples))]
    if sampled_eligible:
        best = max(sampled_eligible, key=lambda t: (tier_scores[t]["posterior_mean"], -_TIER_COST_RANK.get(t, 99)))
    else:
        best = default_tier if default_tier in eligible_tiers else eligible_tiers[0]

    return {
        "recommended_tier": best,
        "recommended_model": tier_scores[best]["model"],
        "shadow_mode": eff_shadow,
        "policy_mode": "shadow" if eff_shadow else "active",
        "sample_count": sum(c[0] for c in counts.values()),
        "tier_scores": tier_scores,
        "reason": f"unified_active_thompson:{best}",
    }


def rank_specialization_triples(
    task_features: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
    *,
    ledger_path: str | Path | None = None,
    task_text: str = "",
    task_family: str = "*",
    model_tiers: Sequence[str] = ("worker", "l3", "l2"),
    shadow_mode: bool | None = None,
    config: Mapping[str, Any] | None = None,
    is_child: bool = True,
    **_: Any,
) -> dict[str, Any]:
    """ACTIVE-by-default specialization triple ranker delegating to ContextualSpecializationBandit."""
    from fractalpus.specialization.bandit import rank_role_overlay_tier_combos

    _ = (task_features, ledger_path)
    eff_shadow = bool(shadow_mode) if shadow_mode is not None else False
    ranked = rank_role_overlay_tier_combos(
        task_text=task_text,
        task_family=task_family,
        candidates=candidates,
        model_tiers=model_tiers,
        config=config,
        is_child=is_child,
    )
    return {
        "shadow_mode": eff_shadow,
        "policy_mode": "shadow" if eff_shadow else "active",
        "fusion_backend": "unified_thompson_bai",
        "ranked": [r.to_dict() for r in ranked],
    }


def summarize_ledger(ledger_path: str | Path | None = None) -> dict[str, Any]:
    target = Path(ledger_path) if ledger_path is not None else Path(DEFAULT_LEDGER_REL)
    rows = _read_jsonl(target)
    by_tier: dict[str, dict[str, int]] = {}
    for r in rows:
        t = str(r.get("model_tier") or r.get("gear") or "unknown").strip().lower()
        bucket = by_tier.setdefault(t, {"count": 0, "passed": 0})
        bucket["count"] += 1
        if bool(r.get("pass_first_try") or r.get("passed") or r.get("verified_pass")):
            bucket["passed"] += 1
    return {
        "ledger_path": str(target),
        "total_records": len(rows),
        "by_tier": by_tier,
        "policy_mode": "active",
    }


def format_summary_text(summary: Mapping[str, Any]) -> str:
    lines = [
        f"Routing Ledger Summary ({summary.get('ledger_path', DEFAULT_LEDGER_REL)})",
        f"  total_records: {summary.get('total_records', 0)}",
        f"  policy_mode:   {summary.get('policy_mode', 'active')}",
    ]
    by_tier = summary.get("by_tier")
    if isinstance(by_tier, Mapping):
        for tier, stats in sorted(by_tier.items()):
            lines.append(f"  - {tier}: count={stats.get('count', 0)} passed={stats.get('passed', 0)}")
    return "\n".join(lines)


def routing_bandit_main(argv: Sequence[str] | None = None) -> int:
    args = list(argv or [])
    if "--json" in args:
        print(json.dumps(summarize_ledger(), indent=2))
    else:
        print(format_summary_text(summarize_ledger()))
    return 0
