"""Causal squad synergy attribution engine (member Shapley & counterfactual drop).

Pure Python 3.10+ standard library implementation (`python -I` compatible).
Extracted from `fractalpus/causal_replay.py` (SING-18B #9804).
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.bus.causal_trace_reducer import (
    CausalNode,
    ExecutionDAG,
    WaveExecutionFactor,
    _extract_outcome,
    _extract_spurious_factors,
    _normalize_complexity,
    _normalize_historical_traces,
    _normalize_overlay_value,
    _pick_first,
    _sanitize_value,
    _to_float,
)
from fractalpus.causal_replay_cells.scm_and_ope import (
    CausalSCM,
    evaluate_routing_policy_dr_ope,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import to_bool as _to_bool

__all__ = [
    "_GENERALIST_ARM_LABELS",
    "_VALID_MEMBER_STATUSES",
    "_VALID_SQUAD_RECOMMENDATIONS",
    "SquadMemberAttributionV1",
    "SquadSynergyAttributionV1",
    "attribute_squad_synergy",
]


# ---------------------------------------------------------------------------
# Causal Squad Synergy Attribution Engine
# ---------------------------------------------------------------------------

_DEFAULT_EVALUATE_ROUTING_POLICY_DR_OPE = evaluate_routing_policy_dr_ope


def _resolve_dr_ope_fn() -> Any:
    """Honor runtime monkeypatches of ``evaluate_routing_policy_dr_ope`` on facade or cell."""
    facade = sys.modules.get("fractalpus.causal_replay")
    if facade is None:
        try:
            facade = importlib.import_module("fractalpus.causal_replay")
        except ImportError:
            facade = None
    if facade is not None:
        facade_fn = getattr(facade, "evaluate_routing_policy_dr_ope", None)
        if facade_fn is not None and facade_fn is not _DEFAULT_EVALUATE_ROUTING_POLICY_DR_OPE:
            return facade_fn
    return evaluate_routing_policy_dr_ope


_GENERALIST_ARM_LABELS = frozenset({"generalist", "generalist_matched_budget", "baseline"})
_VALID_MEMBER_STATUSES = frozenset(
    {"synergy_driver", "solid_contributor", "redundant", "regressing", "spurious_neutral"}
)
_VALID_SQUAD_RECOMMENDATIONS = frozenset(
    {"promote_squad", "expand_squad", "prune_member", "retire_squad", "hold_inconclusive"}
)



@dataclass(frozen=True)
class SquadMemberAttributionV1:
    """Causal synergy attribution for a single member inside a squad."""

    member_id: str
    base_role: str
    overlay_id: str
    shapley_contribution: float
    counterfactual_drop_delta: float
    solo_pass_rate: float
    marginal_synergy: float
    status: str
    evidence_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "member_id": self.member_id,
            "base_role": self.base_role,
            "overlay_id": self.overlay_id,
            "shapley_contribution": self.shapley_contribution,
            "counterfactual_drop_delta": self.counterfactual_drop_delta,
            "solo_pass_rate": self.solo_pass_rate,
            "marginal_synergy": self.marginal_synergy,
            "status": self.status,
            "evidence_count": self.evidence_count,
        }


@dataclass(frozen=True)
class SquadSynergyAttributionV1:
    """Complete causal synergy attribution report for a specialist squad."""

    squad_id: str
    squad_pass_rate: float
    best_solo_pass_rate: float
    generalist_pass_rate: float
    synergy_delta: float
    super_additive_synergy: float
    member_attributions: tuple[SquadMemberAttributionV1, ...]
    spurious_attributions: tuple[dict[str, Any], ...]
    synergy_drivers: tuple[str, ...]
    redundant_members: tuple[str, ...]
    regressing_members: tuple[str, ...]
    recommendation: str
    confounding_adjusted: bool
    dr_ope_summary: dict[str, Any] | None
    evidence_count: int
    report_sha256: str

    def _payload_without_sha(self) -> dict[str, Any]:
        return {
            "squad_id": self.squad_id,
            "squad_pass_rate": self.squad_pass_rate,
            "best_solo_pass_rate": self.best_solo_pass_rate,
            "generalist_pass_rate": self.generalist_pass_rate,
            "synergy_delta": self.synergy_delta,
            "super_additive_synergy": self.super_additive_synergy,
            "member_attributions": [m.to_dict() for m in self.member_attributions],
            "spurious_attributions": [dict(s) for s in self.spurious_attributions],
            "synergy_drivers": list(self.synergy_drivers),
            "redundant_members": list(self.redundant_members),
            "regressing_members": list(self.regressing_members),
            "recommendation": self.recommendation,
            "confounding_adjusted": self.confounding_adjusted,
            "dr_ope_summary": dict(self.dr_ope_summary) if self.dr_ope_summary is not None else None,
            "evidence_count": self.evidence_count,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self._payload_without_sha()
        payload["report_sha256"] = self.report_sha256
        return payload

    def canonical_sha256(self) -> str:
        canonical = json.dumps(
            self._payload_without_sha(),
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_rsi_evidence(self) -> dict[str, Any]:
        raw = {
            "squad_id": self.squad_id,
            "recommendation": self.recommendation,
            "synergy_delta": self.synergy_delta,
            "super_additive_synergy": self.super_additive_synergy,
            "synergy_drivers": list(self.synergy_drivers),
            "redundant_members": list(self.redundant_members),
            "regressing_members": list(self.regressing_members),
            "evidence_count": self.evidence_count,
            "report_sha256": self.report_sha256,
        }
        sanitized = _sanitize_value(raw)
        sanitized["report_sha256"] = self.report_sha256
        return sanitized


def attribute_squad_synergy(
    squad_records: Sequence[Mapping[str, Any]],
    solo_records: Sequence[Mapping[str, Any]],
    *,
    squad_id: str = "",
    historical_traces: Iterable[Any] | None = None,
    min_ess: float = 20.0,
    min_synergy_lift: float = 0.05,
    min_evidence: int = 3,
) -> SquadSynergyAttributionV1:
    """Attribute squad outcome synergy across members and spurious covariates via ExecutionDAG + CausalSCM."""
    resolved_squad_id = str(squad_id).strip()
    evidence_count = len(squad_records)

    # 1. Parse squad records, members, ablation subsets, and spurious covariates.
    member_order: list[str] = []
    member_meta: dict[str, dict[str, Any]] = {}
    member_contrib_scores: dict[str, list[float]] = {}
    member_active_counts: dict[str, int] = {}
    subset_outcomes: dict[frozenset[str], list[float]] = {}
    squad_generalist_outcomes: list[float] = []
    complexities: list[float] = []
    spurious_by_id: dict[str, WaveExecutionFactor] = {}
    reserved_spurious = {"task_complexity", "squad_interaction", "outcome"}

    for rec in squad_records:
        if not resolved_squad_id:
            cand_sid = str(rec.get("squad_id") or "").strip()
            if cand_sid:
                resolved_squad_id = cand_sid

        _, outcome = _extract_outcome(rec)
        if "task_complexity" in rec and rec["task_complexity"] is not None:
            complexities.append(_normalize_complexity(rec["task_complexity"]))

        for gkey in ("generalist_outcome", "baseline_outcome"):
            if gkey in rec and rec[gkey] is not None:
                squad_generalist_outcomes.append(_to_float(rec[gkey], 0.0))
                break

        for sf in _extract_spurious_factors(rec, {}, reserved_spurious):
            if sf.factor_id not in spurious_by_id:
                spurious_by_id[sf.factor_id] = sf

        raw_members = rec.get("members")
        active_ids: set[str] = set()
        if isinstance(raw_members, (list, tuple)):
            for m in raw_members:
                if isinstance(m, str):
                    mid = m.strip()
                    if not mid:
                        continue
                    if ":" in mid:
                        base_role, overlay_id = mid.split(":", 1)
                    else:
                        base_role, overlay_id = mid, "none"
                    is_active = True
                    c_score: float | None = None
                elif isinstance(m, Mapping):
                    base_role = str(_pick_first(m, ("base_role", "role"), "")).strip()
                    overlay_raw = _pick_first(m, ("overlay_id", "overlay"), None)
                    overlay_id = (
                        _normalize_overlay_value(overlay_raw) if overlay_raw is not None else "none"
                    )
                    mid_raw = _pick_first(m, ("member_id", "slot_suffix", "role_id"), None)
                    if mid_raw is not None and str(mid_raw).strip():
                        mid = str(mid_raw).strip()
                    elif base_role:
                        mid = f"{base_role}:{overlay_id}" if overlay_id != "none" else base_role
                    else:
                        mid = overlay_id
                    if not mid:
                        continue
                    if not base_role:
                        base_role = mid.split(":", 1)[0] if ":" in mid else mid
                    if "active" in m and m["active"] is not None:
                        is_active = _to_bool(m["active"], True)
                    elif "present" in m and m["present"] is not None:
                        is_active = _to_bool(m["present"], True)
                    else:
                        is_active = True
                    c_raw = m.get("contribution_score")
                    c_score = _to_float(c_raw, 0.0) if c_raw is not None else None
                else:
                    continue

                if mid not in member_meta:
                    member_order.append(mid)
                    member_meta[mid] = {"base_role": base_role, "overlay_id": overlay_id}
                    member_contrib_scores[mid] = []
                    member_active_counts[mid] = 0
                else:
                    if not member_meta[mid]["base_role"] and base_role:
                        member_meta[mid]["base_role"] = base_role
                    if member_meta[mid]["overlay_id"] in ("", "none") and overlay_id not in ("", "none"):
                        member_meta[mid]["overlay_id"] = overlay_id

                if c_score is not None:
                    member_contrib_scores[mid].append(c_score)
                if is_active:
                    active_ids.add(mid)

        for mid in active_ids:
            member_active_counts[mid] = member_active_counts.get(mid, 0) + 1

        subset_key = frozenset(active_ids)
        subset_outcomes.setdefault(subset_key, []).append(outcome)

    full_member_set = frozenset(member_order)
    subset_pass_rates: dict[frozenset[str], float] = {
        s: (sum(vals) / len(vals)) for s, vals in subset_outcomes.items() if vals
    }

    if full_member_set in subset_pass_rates:
        squad_pass_rate = subset_pass_rates[full_member_set]
    elif subset_outcomes:
        max_size = max(len(s) for s in subset_outcomes)
        largest_vals: list[float] = []
        for s, vals in subset_outcomes.items():
            if len(s) == max_size:
                largest_vals.extend(vals)
        squad_pass_rate = (sum(largest_vals) / len(largest_vals)) if largest_vals else 0.0
    else:
        squad_pass_rate = 0.0

    # 2. Parse solo records & generalist baseline.
    generalist_solo_outcomes: list[float] = []
    other_solo_outcomes: list[float] = []
    solo_by_key: dict[str, list[float]] = {}

    for rec in solo_records:
        _, outcome = _extract_outcome(rec)
        arm = str(rec.get("arm") or "").strip()
        mid = str(rec.get("member_id") or "").strip()
        slot = str(rec.get("slot_suffix") or "").strip()
        rid = str(rec.get("role_id") or "").strip()
        base_role = str(_pick_first(rec, ("base_role", "role"), "")).strip()
        overlay_raw = _pick_first(rec, ("overlay_id", "overlay"), None)
        overlay_id = _normalize_overlay_value(overlay_raw) if overlay_raw is not None else ""

        is_generalist = any(
            lbl.lower() in _GENERALIST_ARM_LABELS for lbl in (arm, mid, rid, base_role) if lbl
        )
        if is_generalist:
            generalist_solo_outcomes.append(outcome)
        else:
            other_solo_outcomes.append(outcome)

        keys_to_add: list[str] = []
        if mid:
            keys_to_add.append(mid)
        if slot:
            keys_to_add.append(slot)
        if rid:
            keys_to_add.append(rid)
        if base_role and overlay_id and overlay_id != "none":
            keys_to_add.append(f"{base_role}:{overlay_id}")
        if base_role:
            keys_to_add.append(base_role)
        if overlay_id and overlay_id != "none":
            keys_to_add.append(overlay_id)
        if arm and not is_generalist:
            keys_to_add.append(arm)

        for key in set(keys_to_add):
            solo_by_key.setdefault(key, []).append(outcome)

    def _lookup_member_solo(mid: str) -> float | None:
        meta = member_meta[mid]
        base_role = str(meta["base_role"])
        overlay_id = str(meta["overlay_id"])
        candidates: list[str] = [mid]
        if base_role and overlay_id and overlay_id != "none":
            candidates.append(f"{base_role}:{overlay_id}")
        if base_role:
            candidates.append(base_role)
        if overlay_id and overlay_id != "none":
            candidates.append(overlay_id)
        for key in candidates:
            vals = solo_by_key.get(key)
            if vals:
                return sum(vals) / len(vals)
        return None

    matched_member_solo: dict[str, float] = {}
    for mid in member_order:
        found = _lookup_member_solo(mid)
        if found is not None:
            matched_member_solo[mid] = found

    if generalist_solo_outcomes:
        generalist_pass_rate = sum(generalist_solo_outcomes) / len(generalist_solo_outcomes)
    elif squad_generalist_outcomes:
        generalist_pass_rate = sum(squad_generalist_outcomes) / len(squad_generalist_outcomes)
    elif matched_member_solo:
        generalist_pass_rate = sum(matched_member_solo.values()) / len(matched_member_solo)
    elif other_solo_outcomes:
        generalist_pass_rate = sum(other_solo_outcomes) / len(other_solo_outcomes)
    else:
        generalist_pass_rate = 0.0

    member_solo_rates: dict[str, float] = {
        mid: matched_member_solo.get(mid, generalist_pass_rate) for mid in member_order
    }

    best_solo_candidates = [member_solo_rates[mid] for mid in member_order]
    if generalist_solo_outcomes:
        best_solo_candidates.append(generalist_pass_rate)
    best_solo_pass_rate = max(best_solo_candidates) if best_solo_candidates else 0.0

    synergy_delta = squad_pass_rate - best_solo_pass_rate
    if member_order:
        super_additive_synergy = squad_pass_rate - (
            generalist_pass_rate
            + sum(member_solo_rates[mid] - generalist_pass_rate for mid in member_order)
        )
    else:
        super_additive_synergy = 0.0

    # 3. Structural Causal ExecutionDAG + CausalSCM blame & counterfactual replay.
    mean_complexity = (sum(complexities) / len(complexities)) if complexities else 0.5
    member_node_ids = [f"member::{mid}" for mid in member_order]
    member_node_map = {mid: f"member::{mid}" for mid in member_order}
    spurious_order = sorted(spurious_by_id.keys())
    spurious_node_ids = [f"spurious::{fid}" for fid in spurious_order]
    spurious_node_map = {fid: f"spurious::{fid}" for fid in spurious_order}

    full_set = frozenset(member_order)
    main_effects: dict[str, float] = {}
    eligible_interaction_members: set[str] = set()
    for mid in member_order:
        c_scores = member_contrib_scores.get(mid, [])
        solo_gain = member_solo_rates[mid] - generalist_pass_rate
        loo_subset = full_set - {mid}
        loo_non_positive = (
            loo_subset in subset_pass_rates
            and subset_pass_rates[loo_subset] >= squad_pass_rate - 0.015
        )
        if c_scores:
            c_mean = sum(c_scores) / len(c_scores)
            if c_mean < -0.02 or abs(c_mean) <= 0.015:
                main_effects[mid] = c_mean
            else:
                main_effects[mid] = solo_gain if mid in matched_member_solo else c_mean
                if not loo_non_positive:
                    eligible_interaction_members.add(mid)
        else:
            main_effects[mid] = solo_gain
            if not loo_non_positive:
                eligible_interaction_members.add(mid)

    interaction_total = squad_pass_rate - (
        generalist_pass_rate + sum(main_effects[mid] for mid in member_order)
    )

    def _active_from_pvals(pvals: Mapping[str, Any]) -> frozenset[str]:
        return frozenset(
            mid
            for mid, nid in member_node_map.items()
            if _to_float(pvals.get(nid, 0.0), 0.0) > 0.5
        )

    def _interaction_mech(pvals: dict[str, Any], _noise: dict[str, Any]) -> float:
        active = _active_from_pvals(pvals)
        if active in subset_pass_rates:
            return float(
                subset_pass_rates[active]
                - (generalist_pass_rate + sum(main_effects[mid] for mid in active))
            )
        if len(active) <= 1:
            return 0.0
        k = len(active & eligible_interaction_members)
        cap_k = len(eligible_interaction_members)
        if k < 2 or cap_k < 2:
            return 0.0
        return float(interaction_total * (k * (k - 1)) / (cap_k * (cap_k - 1)))

    def _outcome_mech(pvals: dict[str, Any], noise: dict[str, Any]) -> float:
        active = _active_from_pvals(pvals)
        return float(
            generalist_pass_rate
            + sum(main_effects[mid] for mid in active)
            + _to_float(pvals.get("squad_interaction", 0.0), 0.0)
            + _to_float(noise.get("outcome", 0.0), 0.0)
        )

    dag_nodes: dict[str, CausalNode] = {
        "task_complexity": CausalNode(
            node_id="task_complexity",
            parents=(),
            value=mean_complexity,
            metadata={"factor_kind": "confounder", "causal": False},
        )
    }

    baselines: dict[str, Any] = {}
    for mid in member_order:
        nid = member_node_map[mid]
        baselines[nid] = 0.0
        dag_nodes[nid] = CausalNode(
            node_id=nid,
            parents=("task_complexity",),
            mechanism=lambda _pvals, noise, _nid=nid: noise.get(_nid, 1.0),
            value=1.0,
            metadata={
                "factor_kind": "squad_member",
                "member_id": mid,
                "baseline_value": 0.0,
                "causal": True,
            },
        )

    dag_nodes["squad_interaction"] = CausalNode(
        node_id="squad_interaction",
        parents=tuple(member_node_ids),
        mechanism=_interaction_mech,
        value=interaction_total,
        metadata={"factor_kind": "squad_interaction", "causal": True},
    )

    for fid in spurious_order:
        sf = spurious_by_id[fid]
        nid = spurious_node_map[fid]
        bval = (
            sf.baseline_value
            if sf.baseline_value is not None
            else CausalSCM._default_baseline(sf.value)
        )
        baselines[nid] = bval
        dag_nodes[nid] = CausalNode(
            node_id=nid,
            parents=("task_complexity",),
            mechanism=lambda _pvals, noise, _nid=nid, _v=sf.value: noise.get(_nid, _v),
            value=sf.value,
            metadata={
                "factor_kind": "spurious_correlate",
                "factor_id": sf.factor_id,
                "name": sf.name,
                "baseline_value": bval,
                "causal": False,
            },
        )

    dag_nodes["outcome"] = CausalNode(
        node_id="outcome",
        parents=tuple(member_node_ids) + ("squad_interaction",),
        mechanism=_outcome_mech,
        value=squad_pass_rate,
        metadata={"factor_kind": "outcome", "causal": False},
    )

    dag = ExecutionDAG(
        nodes=dag_nodes,
        trace_id=resolved_squad_id or "squad-synergy",
        metadata={
            "squad_id": resolved_squad_id,
            "squad_pass_rate": squad_pass_rate,
            "best_solo_pass_rate": best_solo_pass_rate,
            "generalist_pass_rate": generalist_pass_rate,
            "evidence_count": evidence_count,
        },
    )
    dag.topological_order()

    candidate_nodes = member_node_ids + spurious_node_ids
    blame_scores = CausalSCM.attribute_causal_blame(
        dag,
        outcome_node="outcome",
        candidate_nodes=candidate_nodes,
        baseline_values=baselines,
    )
    score_by_id = {s.node_id: s for s in blame_scores}

    member_attributions_list: list[SquadMemberAttributionV1] = []
    for mid in member_order:
        nid = member_node_map[mid]
        score = score_by_id.get(nid)
        shapley_val = float(score.shapley_value) if score is not None else 0.0
        if abs(shapley_val) < 1e-12:
            shapley_val = 0.0

        cf = CausalSCM.counterfactual_replay(
            dag,
            do={nid: baselines[nid]},
            outcome_node="outcome",
            baseline_outcome=squad_pass_rate,
        )
        cf_drop_delta = float(cf["delta"]) if cf["delta"] is not None else 0.0
        if abs(cf_drop_delta) < 1e-12:
            cf_drop_delta = 0.0

        solo_rate = member_solo_rates[mid]
        marginal_synergy = shapley_val - (solo_rate - generalist_pass_rate)
        if abs(marginal_synergy) < 1e-12:
            marginal_synergy = 0.0

        if shapley_val < -0.02 or cf_drop_delta > 0.02:
            status = "regressing"
        elif abs(shapley_val) <= 0.015 and abs(cf_drop_delta) <= 0.015:
            status = "redundant"
        elif shapley_val >= 0.04 and (marginal_synergy > 0.0 or synergy_delta > 0.0):
            status = "synergy_driver"
        else:
            status = "solid_contributor"
        assert status in _VALID_MEMBER_STATUSES

        member_attributions_list.append(
            SquadMemberAttributionV1(
                member_id=mid,
                base_role=str(member_meta[mid]["base_role"]),
                overlay_id=str(member_meta[mid]["overlay_id"]),
                shapley_contribution=shapley_val,
                counterfactual_drop_delta=cf_drop_delta,
                solo_pass_rate=solo_rate,
                marginal_synergy=marginal_synergy,
                status=status,
                evidence_count=member_active_counts.get(mid, 0),
            )
        )

    member_attributions_list.sort(key=lambda m: (-m.shapley_contribution, m.member_id))
    member_attributions = tuple(member_attributions_list)

    spurious_attributions_list: list[dict[str, Any]] = []
    for fid in spurious_order:
        sf = spurious_by_id[fid]
        nid = spurious_node_map[fid]
        score = score_by_id.get(nid)
        sp_shapley = float(score.shapley_value) if score is not None else 0.0
        if abs(sp_shapley) < 1e-12:
            sp_shapley = 0.0
        sp_cf = CausalSCM.counterfactual_replay(
            dag,
            do={nid: baselines[nid]},
            outcome_node="outcome",
            baseline_outcome=squad_pass_rate,
        )
        sp_drop = float(sp_cf["delta"]) if sp_cf["delta"] is not None else 0.0
        if abs(sp_drop) < 1e-12:
            sp_drop = 0.0
        spurious_attributions_list.append(
            {
                "factor_id": sf.factor_id,
                "name": sf.name,
                "shapley_contribution": sp_shapley,
                "counterfactual_drop_delta": sp_drop,
                "status": "spurious_neutral",
            }
        )
    spurious_attributions = tuple(spurious_attributions_list)

    synergy_drivers = tuple(
        m.member_id
        for m in sorted(
            (x for x in member_attributions if x.status == "synergy_driver"),
            key=lambda x: (-x.shapley_contribution, x.member_id),
        )
    )
    redundant_members = tuple(
        m.member_id
        for m in sorted(
            (x for x in member_attributions if x.status == "redundant"),
            key=lambda x: (abs(x.shapley_contribution), x.member_id),
        )
    )
    regressing_members = tuple(
        m.member_id
        for m in sorted(
            (x for x in member_attributions if x.status == "regressing"),
            key=lambda x: (x.shapley_contribution, x.member_id),
        )
    )

    # 4. Optional confounding adjustment via DoublyRobustOPE.
    confounding_adjusted = False
    dr_ope_summary: dict[str, Any] | None = None
    if historical_traces is not None:
        norm_traces = _normalize_historical_traces(historical_traces)
        if norm_traces:
            trace_actions = {tr.action for tr in norm_traces}
            if resolved_squad_id and resolved_squad_id in trace_actions:
                target_action = resolved_squad_id
            elif "squad" in trace_actions:
                target_action = "squad"
            else:
                target_action = resolved_squad_id

            ope_res = _resolve_dr_ope_fn()(
                norm_traces,
                {"default": target_action},
                baseline_value=best_solo_pass_rate,
                min_ess=min_ess,
            )
            confounding_adjusted = True
            dr_ope_summary = {
                "ips": ope_res.ips,
                "snips": ope_res.snips,
                "dm": ope_res.dm,
                "dr": ope_res.dr,
                "ess": ope_res.ess,
                "ci_low": ope_res.ci_low,
                "ci_high": ope_res.ci_high,
                "standard_error": ope_res.standard_error,
                "verdict": ope_res.verdict,
                "n_traces": ope_res.n_traces,
                "clipping_rate": ope_res.clipping_rate,
                "reason": ope_res.reason,
            }

    # 5. Surgical recommendation.
    if evidence_count < min_evidence:
        recommendation = "hold_inconclusive"
    elif synergy_delta < -0.02:
        recommendation = "retire_squad"
    elif regressing_members:
        recommendation = "retire_squad" if synergy_delta <= 0.0 else "prune_member"
    elif synergy_delta >= min_synergy_lift and not redundant_members:
        if (
            confounding_adjusted
            and dr_ope_summary is not None
            and dr_ope_summary.get("verdict") == "REJECTED"
        ):
            recommendation = "hold_inconclusive"
        else:
            recommendation = "promote_squad"
    elif synergy_delta > 0.0 and redundant_members:
        recommendation = "prune_member"
    elif 0.0 < synergy_delta < min_synergy_lift and squad_pass_rate < 0.85:
        recommendation = "expand_squad"
    else:
        recommendation = "hold_inconclusive"
    assert recommendation in _VALID_SQUAD_RECOMMENDATIONS

    provisional = SquadSynergyAttributionV1(
        squad_id=resolved_squad_id,
        squad_pass_rate=squad_pass_rate,
        best_solo_pass_rate=best_solo_pass_rate,
        generalist_pass_rate=generalist_pass_rate,
        synergy_delta=synergy_delta,
        super_additive_synergy=super_additive_synergy,
        member_attributions=member_attributions,
        spurious_attributions=spurious_attributions,
        synergy_drivers=synergy_drivers,
        redundant_members=redundant_members,
        regressing_members=regressing_members,
        recommendation=recommendation,
        confounding_adjusted=confounding_adjusted,
        dr_ope_summary=dr_ope_summary,
        evidence_count=evidence_count,
        report_sha256="",
    )
    return SquadSynergyAttributionV1(
        squad_id=provisional.squad_id,
        squad_pass_rate=provisional.squad_pass_rate,
        best_solo_pass_rate=provisional.best_solo_pass_rate,
        generalist_pass_rate=provisional.generalist_pass_rate,
        synergy_delta=provisional.synergy_delta,
        super_additive_synergy=provisional.super_additive_synergy,
        member_attributions=provisional.member_attributions,
        spurious_attributions=provisional.spurious_attributions,
        synergy_drivers=provisional.synergy_drivers,
        redundant_members=provisional.redundant_members,
        regressing_members=provisional.regressing_members,
        recommendation=provisional.recommendation,
        confounding_adjusted=provisional.confounding_adjusted,
        dr_ope_summary=provisional.dr_ope_summary,
        evidence_count=provisional.evidence_count,
        report_sha256=provisional.canonical_sha256(),
    )
