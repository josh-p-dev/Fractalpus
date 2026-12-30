"""Autonomic integration bridges for Thompson bandit, memory cone, and lane retire."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.eval.intervention_telemetry import (
    InterventionRecord,
    query_interventions,
    record_intervention,
)
from fractalpus.routing.credit_cells.models import (
    InterventionCreditResult,
    WarningTrustState,
    _coerce_record,
)
from fractalpus.routing.credit_cells.scoring import update_scar_and_routing_trust
from fractalpus.routing.credit_cells.store import load_trust_store, save_trust_store

__all__ = [
    "apply_intervention_credit_to_bandit",
    "on_lane_retire_record_intervention_credit",
    "rerank_cone_scars_with_intervention_trust",
]


def apply_intervention_credit_to_bandit(
    bandit: Any,
    records: Iterable[InterventionRecord | Mapping[str, Any]] | None = None,
    *,
    ops_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    trust_store: dict[str, WarningTrustState] | None = None,
    context_defaults: Mapping[str, Any] | None = None,
    persist: bool = False,
) -> dict[str, Any]:
    """Autonomic bridge plugging SS-31 intervention credit into ``ContextualThompsonBandit``."""
    from fractalpus.routing.thompson_bandit import (
        BanditContextKey,
        normalize_complexity_bucket,
    )

    if records is None:
        loaded_records: list[InterventionRecord] = query_interventions(
            ops_dir=ops_dir,
            ledger_path=ledger_path,
        )
    else:
        loaded_records = [_coerce_record(r) for r in records]

    defaults = dict(context_defaults) if context_defaults is not None else {}
    store = (
        trust_store
        if trust_store is not None
        else load_trust_store(ops_dir=ops_dir)
    )
    applied_alpha = 0.0
    applied_beta = 0.0
    adjustments = 0
    results: list[InterventionCreditResult] = []

    for rec in loaded_records:
        res = update_scar_and_routing_trust(
            rec,
            trust_store=store,
            ops_dir=ops_dir,
            persist=False,
        )
        results.append(res)
        if res.routing_prior_alpha_delta == 0.0 and res.routing_prior_beta_delta == 0.0:
            continue
        ctx_map = dict(defaults)
        ctx_map.update(rec.context)
        gear = str(ctx_map.get("gear") or "").strip().lower()
        if not gear:
            continue
        ctx_key = BanditContextKey(
            level=str(ctx_map.get("level") or "*").strip().lower() or "*",
            role=str(ctx_map.get("role") or "*").strip().lower() or "*",
            complexity_bucket=normalize_complexity_bucket(ctx_map.get("complexity_bucket")),
            repo_stack=str(ctx_map.get("repo_stack") or "unknown").strip().lower() or "unknown",
        )
        for backoff_key in ctx_key.backoff_chain():
            posterior = bandit._get_or_create_posterior(backoff_key, gear)
            posterior.alpha = max(1e-6, posterior.alpha + res.routing_prior_alpha_delta)
            posterior.beta = max(1e-6, posterior.beta + res.routing_prior_beta_delta)
        applied_alpha += res.routing_prior_alpha_delta
        applied_beta += res.routing_prior_beta_delta
        adjustments += 1

    if persist:
        save_trust_store(store, ops_dir=ops_dir)

    return {
        "records_processed": len(loaded_records),
        "bandit_adjustments": adjustments,
        "total_alpha_delta": round(applied_alpha, 6),
        "total_beta_delta": round(applied_beta, 6),
        "results": [r.to_dict() for r in results],
    }


def rerank_cone_scars_with_intervention_trust(
    scar_hits: Sequence[Mapping[str, Any]],
    *,
    ops_dir: str | Path | None = None,
    trust_store: Mapping[str, WarningTrustState] | None = None,
) -> list[dict[str, Any]]:
    """Autonomic bridge reranking ``memory_cone_injector`` scar hits by SS-31 trust."""
    store = (
        trust_store
        if trust_store is not None
        else load_trust_store(ops_dir=ops_dir)
    )
    reranked: list[dict[str, Any]] = []
    for raw_hit in scar_hits:
        hit = dict(raw_hit)
        wid = str(hit.get("id") or hit.get("warning_id") or hit.get("scar_id") or "")
        st = store.get(wid)
        base_score = float(hit.get("score", 1.0))
        trust = st.trust_weight if st is not None else 1.0
        priority = st.risk_priority if st is not None else 1.0
        effective_score = base_score * trust * priority
        hit["intervention_trust_weight"] = round(trust, 6)
        hit["intervention_risk_priority"] = round(priority, 6)
        hit["prevented_disaster_count"] = st.prevented_disaster_count if st is not None else 0
        hit["ignored_harmless_streak"] = st.ignored_harmless_streak if st is not None else 0
        hit["effective_score"] = round(effective_score, 6)
        reranked.append(hit)
    reranked.sort(key=lambda item: float(item["effective_score"]), reverse=True)
    return reranked


def on_lane_retire_record_intervention_credit(
    *,
    lane_cid: str,
    outcome: str,
    warnings: Sequence[Mapping[str, Any]] | None = None,
    default_plan_delta_detected: bool = False,
    default_warning_source: str = "hook",
    context: Mapping[str, Any] | None = None,
    ops_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    state_path: str | Path | None = None,
    escalations_path: str | Path | None = None,
    bandit: Any = None,
) -> dict[str, Any]:
    """Autonomic closeout bridge for ``bus/retire.py``.

    Records telemetry for every warning issued during the lane's lifecycle,
    updates persisted SS-31 scar/routing trust state, logs ignored-warning
    escalations, and optionally applies prior adjustments directly to ``bandit``.
    """
    if not warnings:
        return {
            "lane_cid": str(lane_cid),
            "recorded_count": 0,
            "escalations_logged": 0,
            "bandit_adjustments": 0,
            "results": [],
        }

    store = load_trust_store(ops_dir=ops_dir, state_path=state_path)
    recorded: list[InterventionRecord] = []
    results: list[InterventionCreditResult] = []
    escalations_logged = 0

    for item in warnings:
        wid = str(item.get("warning_id") or item.get("id") or item.get("scar_id") or "")
        if not wid:
            continue
        wsrc = str(item.get("warning_source") or default_warning_source)
        issued = bool(item.get("warning_issued", True))
        delta = bool(item.get("plan_delta_detected", default_plan_delta_detected))
        risk = item.get("predicted_risk")
        merged_ctx = dict(context) if context is not None else {}
        if isinstance(item.get("context"), Mapping):
            merged_ctx.update(item["context"])
        rec = record_intervention(
            warning_id=wid,
            warning_source=wsrc,
            warning_issued=issued,
            plan_delta_detected=delta,
            outcome=outcome,
            lane_cid=lane_cid,
            predicted_risk=float(risk) if risk is not None else None,
            context=merged_ctx,
            ops_dir=ops_dir,
            ledger_path=ledger_path,
        )
        recorded.append(rec)
        res = update_scar_and_routing_trust(
            rec,
            trust_store=store,
            ops_dir=ops_dir,
            state_path=state_path,
            escalations_path=escalations_path,
            persist=False,
        )
        results.append(res)
        if res.escalation_logged:
            escalations_logged += 1

    save_trust_store(store, ops_dir=ops_dir, state_path=state_path)

    bandit_adjustments = 0
    if bandit is not None and recorded:
        bridge_res = apply_intervention_credit_to_bandit(
            bandit,
            recorded,
            ops_dir=ops_dir,
            trust_store=load_trust_store(ops_dir=ops_dir, state_path=state_path),
            context_defaults=context,
            persist=False,
        )
        bandit_adjustments = int(bridge_res["bandit_adjustments"])

    return {
        "lane_cid": str(lane_cid),
        "recorded_count": len(recorded),
        "escalations_logged": escalations_logged,
        "bandit_adjustments": bandit_adjustments,
        "results": [r.to_dict() for r in results],
    }
