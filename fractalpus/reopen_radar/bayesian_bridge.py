"""Bayesian Belief DAG -> Reopen Radar bridge (F5-1).

Connects ``BeliefSupersessionGraph`` (reason+expiry supersession DAG),
``belief_dag.bayesian_factor_graph`` (damped loopy belief propagation), and
``ReopenRadarRegistry`` so that when an active superseder is contradicted or a
supersession edge expires, posterior resurgence automatically surfaces and
reopens the dormant hypothesis with an auditable receipt.

Pure Python 3.10+ stdlib only.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import math
from typing import Any

from fractalpus.belief_dag.bayesian_factor_graph import (
    FactorGraph,
    InferenceReceipt,
    run_loopy_bp,
)
from fractalpus.consolidation.supersession_graph import (
    BeliefSupersessionGraph,
    format_utc_iso,
    parse_iso8601_utc,
)
from fractalpus.reopen_radar.models import utc_now_iso
from fractalpus.reopen_radar.registry import ReopenRadarRegistry

SupersessionGraph = BeliefSupersessionGraph

BRIDGE_RECEIPT_SCHEMA = "BayesianReopenBridgeReceiptV1"
DEFAULT_RESURGENCE_PRIOR = 0.75
DEFAULT_NEUTRAL_PRIOR = 0.5
CONTRADICTION_VERIFIED_SCORE = 0.0
CONTRADICTION_STRENGTH = 3.0


@dataclass(frozen=True)
class BridgeAlert:
    """Alert emitted when a dormant hypothesis shows posterior resurgence."""

    hypothesis_id: str
    posterior_true: float
    threshold: float
    reason: str
    triggered_reopen: bool
    supersession_lineage: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "posterior_true": float(self.posterior_true),
            "threshold": float(self.threshold),
            "reason": self.reason,
            "triggered_reopen": bool(self.triggered_reopen),
            "supersession_lineage": list(self.supersession_lineage),
        }


@dataclass(frozen=True)
class BridgeReceipt:
    """Auditable receipt returned by :meth:`BayesianReopenBridge.evaluate_and_bridge`."""

    active_edges_count: int
    expired_edges_pruned: int
    contradicted_beliefs: list[str]
    inference_receipt: InferenceReceipt
    alerts: list[BridgeAlert]
    reopened_ids: list[str]
    schema_version: str = BRIDGE_RECEIPT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "active_edges_count": int(self.active_edges_count),
            "expired_edges_pruned": int(self.expired_edges_pruned),
            "contradicted_beliefs": list(self.contradicted_beliefs),
            "inference_receipt": self.inference_receipt.to_dict(),
            "alerts": [alert.to_dict() for alert in self.alerts],
            "reopened_ids": list(self.reopened_ids),
        }


def _unique_factor_id(existing: Mapping[str, Any], base: str) -> str:
    if base not in existing:
        return base
    suffix = 1
    while f"{base}_{suffix}" in existing:
        suffix += 1
    return f"{base}_{suffix}"


def _validate_probability(value: float, name: str) -> float:
    prob = float(value)
    if not math.isfinite(prob) or prob < 0.0 or prob > 1.0:
        raise ValueError(f"{name} must be a finite probability in [0.0, 1.0], got {value!r}")
    return prob


def _emit_bridge_activation(
    *,
    active_edges_count: int,
    expired_edges_pruned: int,
    contradicted_count: int,
    alerts_count: int,
    reopened_ids: list[str],
    eval_iso: str,
) -> None:
    """Best-effort DecisionContractV1 + DecisionEffectV1 ledger emission."""
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        changed = len(reopened_ids) > 0
        receipt_id = f"bayesian-reopen-bridge-{eval_iso}"
        decision_contract: dict[str, Any] = {
            "schema_version": "DecisionContractV1",
            "producer_id": "reopen_radar.bayesian_bridge",
            "identified_consumer": "reopen_radar.registry",
            "activation_mechanism": "BayesianReopenBridge.evaluate_and_bridge",
            "default_on": True,
        }
        decision_effect: dict[str, Any] = {
            "schema_version": "DecisionEffectV1",
            "producer_id": "reopen_radar.bayesian_bridge",
            "claimed_state": "EFFECTIVE" if changed else "INVOKED",
            "crash_count": 0,
            "behavioral_delta": {
                "changed": changed,
                "before": f"dormant_candidates={alerts_count}",
                "after": f"reopened_ids={','.join(reopened_ids) or 'none'}",
                "receipt_id": receipt_id,
            },
        }
        record_organ_activation(
            "reopen_radar.bayesian_bridge",
            phase="reopen_radar",
            invoked=True,
            effective=changed,
            detail={
                "active_edges_count": active_edges_count,
                "expired_edges_pruned": expired_edges_pruned,
                "contradicted_count": contradicted_count,
                "alerts_count": alerts_count,
                "reopened_count": len(reopened_ids),
                "reopened_ids": list(reopened_ids),
                "evaluated_at_utc": eval_iso,
            },
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
    except Exception:
        # Telemetry must never break belief bridging.
        return


class BayesianReopenBridge:
    """Bridge supersession DAG inference to Reopen Radar hypothesis reopening."""

    def __init__(
        self,
        supersession_graph: BeliefSupersessionGraph,
        radar_registry: ReopenRadarRegistry | None = None,
    ) -> None:
        self.supersession_graph = supersession_graph
        self.radar_registry = radar_registry

    def evaluate_and_bridge(
        self,
        *,
        graph: FactorGraph | None = None,
        belief_priors: Mapping[str, float] | None = None,
        contradicted_beliefs: Sequence[str] = (),
        posterior_reopen_threshold: float = 0.70,
        now_utc: str | datetime | None = None,
        record_to_radar: bool = True,
    ) -> BridgeReceipt:
        """Run Bayesian inference over active supersessions and reopen resurging beliefs."""
        threshold = _validate_probability(
            posterior_reopen_threshold, "posterior_reopen_threshold"
        )

        if now_utc is None:
            eval_iso = utc_now_iso()
            now_dt = parse_iso8601_utc(eval_iso, field_name="now_utc")
        else:
            now_dt = parse_iso8601_utc(now_utc, field_name="now_utc")
            eval_iso = format_utc_iso(now_dt)

        loaded = self.supersession_graph.load()
        active_edges = []
        expired_edges = []
        for edge in loaded.edges:
            if edge.is_expired(now_dt):
                expired_edges.append(edge)
            else:
                active_edges.append(edge)

        contradicted_list: list[str] = []
        contradicted_set: set[str] = set()
        for raw_bid in contradicted_beliefs:
            bid = str(raw_bid).strip()
            if bid and bid not in contradicted_set:
                contradicted_set.add(bid)
                contradicted_list.append(bid)

        all_belief_ids: set[str] = set(contradicted_list)
        active_superseded_ids: set[str] = set()
        expired_superseded_ids: set[str] = set()
        for edge in active_edges:
            all_belief_ids.add(edge.belief_id)
            all_belief_ids.add(edge.superseded_by)
            active_superseded_ids.add(edge.belief_id)
        for edge in expired_edges:
            all_belief_ids.add(edge.belief_id)
            all_belief_ids.add(edge.superseded_by)
            expired_superseded_ids.add(edge.belief_id)

        priors_map: dict[str, float] = {}
        if belief_priors is not None:
            for raw_bid, raw_p in belief_priors.items():
                bid = str(raw_bid).strip()
                if not bid:
                    continue
                priors_map[bid] = _validate_probability(raw_p, f"belief_priors[{bid!r}]")
                all_belief_ids.add(bid)

        superseded_all = active_superseded_ids | expired_superseded_ids
        active_resolutions: dict[str, str] = {}
        superseder_contradicted_ids: set[str] = set()
        expired_unresuperseded_ids: set[str] = set()
        dormant_hypotheses: list[str] = []

        for bid in sorted(superseded_all):
            active_target = self.supersession_graph.resolve_active_belief(bid, now_utc=now_dt)
            active_resolutions[bid] = active_target
            is_superseder_contra = active_target != bid and active_target in contradicted_set
            is_expired_only = bid in expired_superseded_ids and active_target == bid
            if is_superseder_contra:
                superseder_contradicted_ids.add(bid)
            if is_expired_only:
                expired_unresuperseded_ids.add(bid)
            if is_superseder_contra or is_expired_only:
                dormant_hypotheses.append(bid)

        fg = graph if graph is not None else FactorGraph()
        for bid in sorted(all_belief_ids):
            if bid in fg.variables:
                continue
            if bid in priors_map:
                p = priors_map[bid]
            elif bid in superseder_contradicted_ids or bid in expired_unresuperseded_ids:
                p = DEFAULT_RESURGENCE_PRIOR
            else:
                p = DEFAULT_NEUTRAL_PRIOR
            fg.add_variable(bid, cardinality=2, prior=[1.0 - p, p])

        for idx, edge in enumerate(active_edges):
            fid = _unique_factor_id(
                fg.factors, f"sup_excl_{idx}_{edge.belief_id}_{edge.superseded_by}"
            )
            fg.add_supersession_exclusion_factor(
                fid, edge.belief_id, edge.superseded_by, active=True
            )

        for idx, bid in enumerate(contradicted_list):
            fid = _unique_factor_id(fg.factors, f"contra_ver_{idx}_{bid}")
            fg.add_verification_evidence_factor(
                fid,
                bid,
                verified_score=CONTRADICTION_VERIFIED_SCORE,
                strength=CONTRADICTION_STRENGTH,
            )

        inference_receipt = run_loopy_bp(
            fg,
            mode="sum_product",
            exact_fallback_max_states=1024,
        )

        alerts: list[BridgeAlert] = []
        reopened_ids: list[str] = []

        for bid in dormant_hypotheses:
            marginal = inference_receipt.marginals.get(bid)
            if marginal is None or len(marginal) < 2:
                continue
            posterior_true = float(marginal[1])
            lineage = list(
                self.supersession_graph.resolve_detail(bid, now_utc=now_dt).chain
            )
            if posterior_true < threshold:
                continue

            if bid in superseder_contradicted_ids:
                reason = "active superseder contradicted; posterior resurgence"
            elif bid in expired_unresuperseded_ids:
                reason = "supersession expired; posterior resurgence"
            else:
                reason = "posterior exceeded reopen threshold"

            if record_to_radar and self.radar_registry is not None:
                existing = self.radar_registry.get(bid)
                if existing is None:
                    self.radar_registry.register(
                        hypothesis_id=bid,
                        title=f"Resurfaced belief {bid}",
                        reason_deferred="superseded",
                        status="dormant",
                        now_utc=eval_iso,
                    )
                    existing = self.radar_registry.get(bid)
                if existing is not None and existing.status == "dormant":
                    self.radar_registry.reopen(
                        bid,
                        reason=reason,
                        evidence={
                            "posterior_true": posterior_true,
                            "threshold": threshold,
                            "lineage": lineage,
                        },
                        source_paths=("bayesian_bridge",),
                        now_utc=eval_iso,
                    )
                    reopened_ids.append(bid)

            alerts.append(
                BridgeAlert(
                    hypothesis_id=bid,
                    posterior_true=posterior_true,
                    threshold=threshold,
                    reason=reason,
                    triggered_reopen=True,
                    supersession_lineage=lineage,
                )
            )

        _emit_bridge_activation(
            active_edges_count=len(active_edges),
            expired_edges_pruned=len(expired_edges),
            contradicted_count=len(contradicted_list),
            alerts_count=len(alerts),
            reopened_ids=reopened_ids,
            eval_iso=eval_iso,
        )

        return BridgeReceipt(
            active_edges_count=len(active_edges),
            expired_edges_pruned=len(expired_edges),
            contradicted_beliefs=contradicted_list,
            inference_receipt=inference_receipt,
            alerts=alerts,
            reopened_ids=reopened_ids,
        )


__all__ = [
    "BRIDGE_RECEIPT_SCHEMA",
    "BayesianReopenBridge",
    "BridgeAlert",
    "BridgeReceipt",
    "SupersessionGraph",
]
