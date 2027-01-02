"""Wave causal replay attribution engine (single-wave and cohort Shapley/DR-OPE).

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
    BlameScore,
    LoggedTrace,
    WaveExecutionFactor,
    _extract_outcome,
    _normalize_historical_traces,
    _sanitize_value,
    _to_float,
    _values_equal,
    build_wave_execution_dag,
    sanitize_text,
)
from fractalpus.causal_replay_cells.scm_and_ope import (
    CausalSCM,
    evaluate_routing_policy_dr_ope,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    build_rsi_recommendation as _build_rsi_recommendation_cell,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    direction_from_shapley as _direction_from_shapley_cell,
)

__all__ = [
    "_DEFAULT_CUSTOM_PRIOR_WEIGHT",
    "_DEFAULT_PRIOR_WEIGHTS",
    "_EPSILON",
    "_VALID_RSI_ACTIONS",
    "WaveAttributionEntry",
    "WaveCausalAttributionReport",
    "_build_rsi_recommendation",
    "_direction_from_shapley",
    "attribute_wave_cohort",
    "attribute_wave_outcome",
]


# ---------------------------------------------------------------------------
# Wave Causal Replay Attribution Engine
# ---------------------------------------------------------------------------

_DEFAULT_PRIOR_WEIGHTS: dict[str, float] = {
    "specialization_overlay": 0.35,
    "decomposition_topology": 0.25,
    "tool_reflex": 0.20,
    "model_tier": 0.15,
    "guard_policy": 0.05,
}
_DEFAULT_CUSTOM_PRIOR_WEIGHT = 0.15
_EPSILON = 1e-9
_VALID_RSI_ACTIONS = frozenset(
    {
        "promote_overlay",
        "revert_overlay",
        "tune_topology",
        "quarantine_reflex",
        "hold_inconclusive",
    }
)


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


def _direction_from_shapley(shapley_value: float) -> str:
    return _direction_from_shapley_cell(shapley_value, epsilon=_EPSILON)


def _build_rsi_recommendation(
    *,
    factor_kind: str,
    name: str,
    shapley_value: float,
    interventional_delta: float,
    direction: str,
    dr_ope_verdict: str | None = None,
) -> dict[str, Any]:
    return _build_rsi_recommendation_cell(
        factor_kind=factor_kind,
        name=name,
        shapley_value=shapley_value,
        interventional_delta=interventional_delta,
        direction=direction,
        dr_ope_verdict=dr_ope_verdict,
        valid_actions=_VALID_RSI_ACTIONS,
        sanitize_fn=sanitize_text,
    )


@dataclass(frozen=True)
class WaveAttributionEntry:
    """Causal attribution score and counterfactual deltas for a single wave factor."""

    factor_id: str
    factor_kind: str
    name: str
    responsibility: float
    shapley_value: float
    interventional_delta: float
    counterfactual_pass_delta: float
    counterfactual_cost_delta: float
    direction: str
    is_root_cause: bool
    confidence: float
    evidence_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor_id": self.factor_id,
            "factor_kind": self.factor_kind,
            "name": self.name,
            "responsibility": self.responsibility,
            "shapley_value": self.shapley_value,
            "interventional_delta": self.interventional_delta,
            "counterfactual_pass_delta": self.counterfactual_pass_delta,
            "counterfactual_cost_delta": self.counterfactual_cost_delta,
            "direction": self.direction,
            "is_root_cause": self.is_root_cause,
            "confidence": self.confidence,
            "evidence_count": self.evidence_count,
        }


@dataclass(frozen=True)
class WaveCausalAttributionReport:
    """Complete counterfactual attribution report for a single wave execution."""

    wave_id: str
    trace_id: str
    outcome_metric: str
    factual_outcome: float
    baseline_outcome: float
    net_delta: float
    attributions: tuple[WaveAttributionEntry, ...]
    top_win_drivers: tuple[str, ...]
    top_regression_drivers: tuple[str, ...]
    confounding_adjusted: bool
    dr_ope_summary: dict[str, Any] | None
    rsi_recommendations: tuple[dict[str, Any], ...]
    report_sha256: str

    def _payload_without_sha(self) -> dict[str, Any]:
        return {
            "wave_id": self.wave_id,
            "trace_id": self.trace_id,
            "outcome_metric": self.outcome_metric,
            "factual_outcome": self.factual_outcome,
            "baseline_outcome": self.baseline_outcome,
            "net_delta": self.net_delta,
            "attributions": [entry.to_dict() for entry in self.attributions],
            "top_win_drivers": list(self.top_win_drivers),
            "top_regression_drivers": list(self.top_regression_drivers),
            "confounding_adjusted": self.confounding_adjusted,
            "dr_ope_summary": dict(self.dr_ope_summary) if self.dr_ope_summary is not None else None,
            "rsi_recommendations": [dict(rec) for rec in self.rsi_recommendations],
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
        sanitized = _sanitize_value(self.to_dict())
        sanitized["report_sha256"] = self.report_sha256
        return sanitized



def attribute_wave_outcome(
    wave_record: Mapping[str, Any],
    *,
    baseline_record: Mapping[str, Any] | None = None,
    outcome_node: str = "outcome",
    historical_traces: Iterable[Any] | None = None,
    min_ess: float = 20.0,
) -> WaveCausalAttributionReport:
    """Attribute a wave execution outcome across causal and spurious factors with optional DR-OPE."""
    merged_record: dict[str, Any] = dict(wave_record)
    merged_baselines: dict[str, Any] = (
        dict(wave_record["baseline_values"])
        if isinstance(wave_record.get("baseline_values"), Mapping)
        else {}
    )

    if baseline_record is not None:
        _, base_rec_outcome = _extract_outcome(baseline_record)
        if "baseline_outcome" not in merged_record or merged_record["baseline_outcome"] is None:
            merged_record["baseline_outcome"] = base_rec_outcome
        if (
            ("baseline_cost_usd" not in merged_record or merged_record["baseline_cost_usd"] is None)
            and "cost_usd" in baseline_record
            and baseline_record["cost_usd"] is not None
        ):
            merged_record["baseline_cost_usd"] = _to_float(baseline_record["cost_usd"], 0.0)
        for key in (
            "decomposition_topology",
            "topology",
            "specialization_overlay",
            "overlay",
            "overlay_ids",
            "tool_reflex",
            "reflex_id",
            "model_tier",
            "guard_policy",
        ):
            if key in baseline_record and baseline_record[key] is not None:
                merged_baselines.setdefault(key, baseline_record[key])
        for sp_key in ("spurious_correlate", "spurious_covariate", "spurious_factors"):
            if sp_key in baseline_record and baseline_record[sp_key] is not None:
                sp_val = baseline_record[sp_key]
                if isinstance(sp_val, Mapping):
                    for k, v in sp_val.items():
                        merged_baselines.setdefault(str(k), v)
                elif isinstance(sp_val, (list, tuple)):
                    for idx, item in enumerate(sp_val):
                        if isinstance(item, WaveExecutionFactor):
                            merged_baselines.setdefault(item.factor_id, item.value)
                        elif isinstance(item, Mapping):
                            fid = str(item.get("factor_id") or item.get("name") or f"{sp_key}_{idx}")
                            if "value" in item:
                                merged_baselines.setdefault(fid, item["value"])
                else:
                    merged_baselines.setdefault(sp_key, sp_val)

    merged_record["baseline_values"] = merged_baselines

    dag = build_wave_execution_dag(merged_record)
    dag_meta = dag.metadata or {}
    wave_id = str(dag_meta.get("wave_id", ""))
    outcome_metric = str(dag_meta.get("outcome_metric", "outcome"))
    factual_outcome = _to_float(dag.nodes[outcome_node].value, 0.0)
    baseline_outcome = _to_float(dag_meta.get("baseline_outcome"), 0.0)
    net_delta = factual_outcome - baseline_outcome
    factual_cost = _to_float(dag_meta.get("cost_usd"), 0.0)
    baseline_cost = _to_float(dag_meta.get("baseline_cost_usd"), factual_cost)

    causal_ids = [str(nid) for nid in dag_meta.get("causal_factors", []) if nid in dag.nodes]
    spurious_ids = [str(nid) for nid in dag_meta.get("spurious_factors", []) if nid in dag.nodes]
    candidates = causal_ids + spurious_ids

    baselines: dict[str, Any] = {}
    for nid in candidates:
        meta = dag.nodes[nid].metadata or {}
        if "baseline_value" in meta:
            baselines[nid] = meta["baseline_value"]
        else:
            baselines[nid] = CausalSCM._default_baseline(dag.nodes[nid].value)

    blame_scores = CausalSCM.attribute_causal_blame(
        dag,
        outcome_node=outcome_node,
        candidate_nodes=candidates,
        baseline_values=baselines,
    )
    score_by_id = {s.node_id: s for s in blame_scores}

    # Confounding adjustment via DoublyRobustOPE when historical traces are provided.
    confounding_adjusted = False
    dr_ope_summary: dict[str, Any] | None = None
    norm_traces: list[LoggedTrace] = []
    if historical_traces is not None:
        norm_traces = _normalize_historical_traces(historical_traces)
        if norm_traces:
            factual_overlay = str(dag.nodes["specialization_overlay"].value) if "specialization_overlay" in dag.nodes else "none"
            factual_tier = str(dag.nodes["model_tier"].value) if "model_tier" in dag.nodes else "default"
            if factual_overlay not in ("", "none", "default"):
                primary_action = factual_overlay
            elif factual_tier not in ("", "default"):
                primary_action = factual_tier
            else:
                primary_action = "default"

            ope_res = _resolve_dr_ope_fn()(
                norm_traces,
                {"default": primary_action},
                baseline_value=baseline_outcome,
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

    evidence_count = max(1, len(norm_traces))
    ope_verdict = dr_ope_summary["verdict"] if dr_ope_summary is not None else None

    entries: list[WaveAttributionEntry] = []
    for nid in candidates:
        node = dag.nodes[nid]
        meta = node.metadata or {}
        score = score_by_id.get(
            nid,
            BlameScore(
                node_id=nid,
                responsibility=0.0,
                shapley_value=0.0,
                interventional_delta=0.0,
                is_root_cause=False,
            ),
        )
        cf_res = CausalSCM.counterfactual_replay(
            dag,
            do={nid: baselines[nid]},
            outcome_node=outcome_node,
            baseline_outcome=factual_outcome,
        )
        cf_pass_delta = (
            float(cf_res["counterfactual_outcome"]) - factual_outcome
            if cf_res["counterfactual_outcome"] is not None
            else 0.0
        )

        is_causal = bool(meta.get("causal", False))
        unchanged = _values_equal(node.value, baselines[nid])
        cost_eff = meta.get("cost_effect")
        if not is_causal or unchanged:
            cf_cost_delta = 0.0
        elif cost_eff is not None:
            cf_cost_delta = -float(cost_eff)
        else:
            cf_cost_delta = (baseline_cost - factual_cost) * score.responsibility

        direction = _direction_from_shapley(score.shapley_value)
        if not is_causal or direction == "neutral":
            confidence = 0.0
        else:
            mag = min(1.0, abs(score.shapley_value) / 0.25)
            if confounding_adjusted:
                sample_factor = min(1.0, 0.5 + 0.5 * (evidence_count / max(1.0, min_ess)))
                if ope_verdict == "CONFIRMED":
                    ope_factor = 1.0
                elif ope_verdict == "REJECTED":
                    ope_factor = 0.35 if direction == "win_driver" else 1.0
                else:
                    ope_factor = 0.65
            else:
                sample_factor = 0.6
                ope_factor = 0.85
            confidence = max(0.0, min(1.0, mag * sample_factor * ope_factor))

        entries.append(
            WaveAttributionEntry(
                factor_id=nid,
                factor_kind=str(meta.get("factor_kind", nid)),
                name=str(meta.get("name", nid)),
                responsibility=float(score.responsibility),
                shapley_value=float(score.shapley_value),
                interventional_delta=float(score.interventional_delta),
                counterfactual_pass_delta=float(cf_pass_delta),
                counterfactual_cost_delta=float(cf_cost_delta),
                direction=direction,
                is_root_cause=bool(score.is_root_cause and is_causal),
                confidence=float(confidence),
                evidence_count=evidence_count,
            )
        )

    entries.sort(key=lambda e: (-e.responsibility, -abs(e.shapley_value), e.factor_id))

    top_win_drivers = tuple(
        e.name
        for e in sorted(
            (x for x in entries if x.direction == "win_driver"),
            key=lambda x: (-x.shapley_value, x.factor_id),
        )
    )
    top_regression_drivers = tuple(
        e.name
        for e in sorted(
            (x for x in entries if x.direction == "regression_driver"),
            key=lambda x: (x.shapley_value, x.factor_id),
        )
    )

    recs: list[dict[str, Any]] = []
    for e in sorted(entries, key=lambda x: (-abs(x.shapley_value), x.factor_id)):
        if e.direction == "neutral" or e.factor_kind == "spurious_correlate":
            continue
        recs.append(
            _build_rsi_recommendation(
                factor_kind=e.factor_kind,
                name=e.name,
                shapley_value=e.shapley_value,
                interventional_delta=e.interventional_delta,
                direction=e.direction,
                dr_ope_verdict=ope_verdict,
            )
        )
    if not recs:
        recs.append(
            _build_rsi_recommendation(
                factor_kind="wave",
                name=wave_id or dag.trace_id,
                shapley_value=0.0,
                interventional_delta=0.0,
                direction="neutral",
                dr_ope_verdict=ope_verdict,
            )
        )

    provisional = WaveCausalAttributionReport(
        wave_id=wave_id,
        trace_id=dag.trace_id,
        outcome_metric=outcome_metric,
        factual_outcome=factual_outcome,
        baseline_outcome=baseline_outcome,
        net_delta=net_delta,
        attributions=tuple(entries),
        top_win_drivers=top_win_drivers,
        top_regression_drivers=top_regression_drivers,
        confounding_adjusted=confounding_adjusted,
        dr_ope_summary=dr_ope_summary,
        rsi_recommendations=tuple(recs),
        report_sha256="",
    )
    return WaveCausalAttributionReport(
        wave_id=provisional.wave_id,
        trace_id=provisional.trace_id,
        outcome_metric=provisional.outcome_metric,
        factual_outcome=provisional.factual_outcome,
        baseline_outcome=provisional.baseline_outcome,
        net_delta=provisional.net_delta,
        attributions=provisional.attributions,
        top_win_drivers=provisional.top_win_drivers,
        top_regression_drivers=provisional.top_regression_drivers,
        confounding_adjusted=provisional.confounding_adjusted,
        dr_ope_summary=provisional.dr_ope_summary,
        rsi_recommendations=provisional.rsi_recommendations,
        report_sha256=provisional.canonical_sha256(),
    )


def attribute_wave_cohort(
    wave_records: Sequence[Mapping[str, Any]],
    *,
    baseline_records: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    historical_traces: Iterable[Any] | None = None,
    wave_id: str = "",
) -> dict[str, Any]:
    """Aggregate causal wave attribution across a cohort of execution records."""
    trace_list = list(historical_traces) if historical_traces is not None else None
    reports: list[WaveCausalAttributionReport] = []

    for idx, rec in enumerate(wave_records):
        if isinstance(baseline_records, Mapping):
            base_rec: Mapping[str, Any] | None = baseline_records
        elif isinstance(baseline_records, Sequence) and idx < len(baseline_records):
            base_rec = baseline_records[idx]
        else:
            base_rec = None
        reports.append(
            attribute_wave_outcome(
                rec,
                baseline_record=base_rec,
                historical_traces=trace_list,
            )
        )

    record_count = len(reports)
    if record_count == 0:
        empty_rec = _build_rsi_recommendation(
            factor_kind="cohort",
            name=wave_id or "empty",
            shapley_value=0.0,
            interventional_delta=0.0,
            direction="neutral",
            dr_ope_verdict=None,
        )
        rsi_evidence = _sanitize_value(
            {
                "wave_id": wave_id,
                "record_count": 0,
                "mean_factual_outcome": 0.0,
                "mean_baseline_outcome": 0.0,
                "mean_net_delta": 0.0,
                "top_win_drivers": [],
                "top_regression_drivers": [],
                "confounding_adjusted": False,
                "dr_ope_summary": None,
                "rsi_recommendations": [empty_rec],
            }
        )
        return {
            "wave_id": wave_id,
            "record_count": 0,
            "mean_factual_outcome": 0.0,
            "mean_baseline_outcome": 0.0,
            "mean_net_delta": 0.0,
            "by_factor": [],
            "top_win_drivers": [],
            "top_regression_drivers": [],
            "confounding_adjusted": False,
            "dr_ope_summary": None,
            "rsi_recommendations": [empty_rec],
            "rsi_evidence": rsi_evidence,
            "reports": [],
        }

    resolved_wave_id = wave_id or reports[0].wave_id
    mean_factual = sum(r.factual_outcome for r in reports) / record_count
    mean_baseline = sum(r.baseline_outcome for r in reports) / record_count
    mean_net = sum(r.net_delta for r in reports) / record_count

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for report in reports:
        for entry in report.attributions:
            key = (entry.factor_kind, entry.name)
            bucket = grouped.get(key)
            if bucket is None:
                bucket = {
                    "factor_kind": entry.factor_kind,
                    "name": entry.name,
                    "count": 0,
                    "total_shapley": 0.0,
                    "total_responsibility": 0.0,
                    "total_interventional_delta": 0.0,
                    "total_cf_pass_delta": 0.0,
                    "total_cf_cost_delta": 0.0,
                    "win_count": 0,
                    "regression_count": 0,
                    "neutral_count": 0,
                }
                grouped[key] = bucket
            bucket["count"] += 1
            bucket["total_shapley"] += entry.shapley_value
            bucket["total_responsibility"] += entry.responsibility
            bucket["total_interventional_delta"] += entry.interventional_delta
            bucket["total_cf_pass_delta"] += entry.counterfactual_pass_delta
            bucket["total_cf_cost_delta"] += entry.counterfactual_cost_delta
            if entry.direction == "win_driver":
                bucket["win_count"] += 1
            elif entry.direction == "regression_driver":
                bucket["regression_count"] += 1
            else:
                bucket["neutral_count"] += 1

    by_factor: list[dict[str, Any]] = []
    for key in sorted(grouped.keys()):
        b = grouped[key]
        cnt = b["count"]
        mean_shapley = b["total_shapley"] / cnt
        by_factor.append(
            {
                "factor_kind": b["factor_kind"],
                "name": b["name"],
                "count": cnt,
                "mean_shapley": mean_shapley,
                "total_shapley": b["total_shapley"],
                "mean_responsibility": b["total_responsibility"] / cnt,
                "mean_interventional_delta": b["total_interventional_delta"] / cnt,
                "mean_counterfactual_pass_delta": b["total_cf_pass_delta"] / cnt,
                "mean_counterfactual_cost_delta": b["total_cf_cost_delta"] / cnt,
                "win_count": b["win_count"],
                "regression_count": b["regression_count"],
                "neutral_count": b["neutral_count"],
                "direction": _direction_from_shapley(mean_shapley),
            }
        )

    top_win_drivers = sorted(
        (d for d in by_factor if d["mean_shapley"] > _EPSILON),
        key=lambda d: (-d["mean_shapley"], d["factor_kind"], d["name"]),
    )
    top_regression_drivers = sorted(
        (d for d in by_factor if d["mean_shapley"] < -_EPSILON),
        key=lambda d: (d["mean_shapley"], d["factor_kind"], d["name"]),
    )

    confounding_adjusted = any(r.confounding_adjusted for r in reports)
    dr_ope_summary = next(
        (dict(r.dr_ope_summary) for r in reports if r.dr_ope_summary is not None),
        None,
    )
    ope_verdict = dr_ope_summary["verdict"] if dr_ope_summary is not None else None

    cohort_recs: list[dict[str, Any]] = []
    for d in sorted(by_factor, key=lambda x: (-abs(x["mean_shapley"]), x["factor_kind"], x["name"])):
        if d["direction"] == "neutral" or d["factor_kind"] == "spurious_correlate":
            continue
        cohort_recs.append(
            _build_rsi_recommendation(
                factor_kind=d["factor_kind"],
                name=d["name"],
                shapley_value=d["mean_shapley"],
                interventional_delta=d["mean_interventional_delta"],
                direction=d["direction"],
                dr_ope_verdict=ope_verdict,
            )
        )
    if not cohort_recs:
        cohort_recs.append(
            _build_rsi_recommendation(
                factor_kind="cohort",
                name=resolved_wave_id or "cohort",
                shapley_value=0.0,
                interventional_delta=0.0,
                direction="neutral",
                dr_ope_verdict=ope_verdict,
            )
        )

    rsi_evidence = _sanitize_value(
        {
            "wave_id": resolved_wave_id,
            "record_count": record_count,
            "mean_factual_outcome": mean_factual,
            "mean_baseline_outcome": mean_baseline,
            "mean_net_delta": mean_net,
            "top_win_drivers": top_win_drivers,
            "top_regression_drivers": top_regression_drivers,
            "confounding_adjusted": confounding_adjusted,
            "dr_ope_summary": dr_ope_summary,
            "rsi_recommendations": cohort_recs,
        }
    )

    return {
        "wave_id": resolved_wave_id,
        "record_count": record_count,
        "mean_factual_outcome": mean_factual,
        "mean_baseline_outcome": mean_baseline,
        "mean_net_delta": mean_net,
        "by_factor": by_factor,
        "top_win_drivers": top_win_drivers,
        "top_regression_drivers": top_regression_drivers,
        "confounding_adjusted": confounding_adjusted,
        "dr_ope_summary": dr_ope_summary,
        "rsi_recommendations": cohort_recs,
        "rsi_evidence": rsi_evidence,
        "reports": [r.to_dict() for r in reports],
    }
