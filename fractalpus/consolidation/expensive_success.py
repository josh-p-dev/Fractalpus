"""Expensive Success Detector (#2685 — THE_LEGIBLE_NET & Consequential Intelligence).

Detects tasks/waves that succeeded (``exit_code == 0`` / merged) ONLY after
excessive retries, high turn/token burn, redundant shell thrashing, or avoidable
escalations.

Uses a data-driven fitted Pareto cost band (never a blind 0.5 cutoff) and a
3-outcome consequential gate (``act`` / ``escalate`` / ``hold``) with an
injectable judge callable that satisfies ``run_perturbation_suite`` (SS-09..SS-11).

Targets **3-Gear Pareto Uplift** pipelines (``S0 + S1 Jev 1.16.0 + S2 DeepSeek
V4.1-1214:floor + subscription_harness``) rather than flattening expensive
successes into brittle S0-only zero-cost scripts.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fractalpus.eval.consequential_perturbation import JudgeFn

Decision = Literal["act", "escalate", "hold"]

_SUCCESS_STATUSES: frozenset[str] = frozenset(
    {"ok", "success", "succeeded", "pass", "passed", "merged", "done", "completed"}
)


@dataclass(frozen=True)
class ParetoCostBand:
    """Data-driven Pareto cost band fitted from observed successful runs."""

    retries_p75: float
    turns_p75: float
    tokens_p75: float
    redundant_cmds_p75: float
    escalations_p75: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "retries_p75": self.retries_p75,
            "turns_p75": self.turns_p75,
            "tokens_p75": self.tokens_p75,
            "redundant_cmds_p75": self.redundant_cmds_p75,
            "escalations_p75": self.escalations_p75,
            "sample_count": self.sample_count,
        }


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(
        float(v)
        for v in values
        if not isinstance(v, bool) and math.isfinite(float(v))
    )
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    pct_val = float(pct) if not isinstance(pct, bool) and math.isfinite(float(pct)) else 0.0
    idx = (len(ordered) - 1) * max(0.0, min(1.0, pct_val))
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 4)


def _is_successful_record(record: Mapping[str, Any]) -> bool:
    exit_code = record.get("exit_code")
    if (
        (not isinstance(exit_code, bool) and exit_code == 0)
        or record.get("merged") is True
        or record.get("succeeded") is True
    ):
        return True
    status = str(record.get("status") or record.get("outcome") or "").strip().lower()
    return status in _SUCCESS_STATUSES


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _parse_optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    norm = str(value).strip().lower()
    if norm in {"true", "yes", "1"}:
        return True
    if norm in {"false", "no", "0"}:
        return False
    return None


def _extract_cost_vector(record: Mapping[str, Any]) -> dict[str, float]:
    retries = _safe_float(record.get("retries", record.get("retry_count", 0)), 0.0)
    turns = _safe_float(record.get("turns", record.get("turn_count", 1)), 1.0)
    tokens = _safe_float(record.get("tokens", record.get("total_tokens", 0)), 0.0)
    escalations = _safe_float(
        record.get("avoidable_escalations", record.get("escalations", 0)), 0.0
    )

    redundant_cmds = _safe_float(record.get("redundant_shell_cmds", 0), 0.0)
    if redundant_cmds == 0.0:
        cmds = record.get("commands") or record.get("shell_commands") or []
        if isinstance(cmds, Sequence) and not isinstance(cmds, (str, bytes)):
            normalized = [str(c).strip() for c in cmds if str(c).strip()]
            redundant_cmds = float(max(0, len(normalized) - len(set(normalized))))

    return {
        "retries": max(0.0, retries),
        "turns": max(0.0, turns),
        "tokens": max(0.0, tokens),
        "redundant_cmds": max(0.0, redundant_cmds),
        "escalations": max(0.0, escalations),
    }


def fit_pareto_cost_band(records: Sequence[Mapping[str, Any]]) -> ParetoCostBand:
    """Fit a Pareto cost band (p75 + IQR headroom) from observed successful runs."""
    successful = [_extract_cost_vector(r) for r in records if _is_successful_record(r)]
    if not successful:
        return ParetoCostBand(
            retries_p75=1.0,
            turns_p75=6.0,
            tokens_p75=12000.0,
            redundant_cmds_p75=1.0,
            escalations_p75=0.0,
            sample_count=0,
        )

    def _band_limit(key: str, floor: float) -> float:
        vals = [v[key] for v in successful]
        p25 = _percentile(vals, 0.25)
        p75 = _percentile(vals, 0.75)
        iqr = max(0.0, p75 - p25)
        return round(max(floor, p75 + 0.5 * iqr), 4)

    return ParetoCostBand(
        retries_p75=_band_limit("retries", 1.0),
        turns_p75=_band_limit("turns", 4.0),
        tokens_p75=_band_limit("tokens", 4000.0),
        redundant_cmds_p75=_band_limit("redundant_cmds", 1.0),
        escalations_p75=_band_limit("escalations", 0.0),
        sample_count=len(successful),
    )


def _build_pareto_uplift_tiers(
    costs: Mapping[str, float],
    band: ParetoCostBand,
) -> list[str]:
    """Select the 3-Gear Pareto Uplift tier stack for an expensive success."""
    tiers = ["s0", "s1_jev", "s2_deepseek_floor"]
    if (
        costs.get("turns", 0.0) > band.turns_p75
        or costs.get("tokens", 0.0) > band.tokens_p75
        or costs.get("escalations", 0.0) > band.escalations_p75
    ):
        tiers.append("subscription_harness")
    return tiers


def evaluate_expensive_success(
    record: Mapping[str, Any],
    judge_fn: JudgeFn | None = None,
    *,
    pareto_band: ParetoCostBand | None = None,
) -> dict[str, Any]:
    """Evaluate a single task/wave record through the 3-outcome consequential gate.

    Returns ``outcome`` / ``decision`` in ``{"act", "escalate", "hold"}``:
    - ``act``: promote to a **3-Gear Pareto Uplift** pipeline
      (``S0 + S1 Jev 1.16.0 + S2 DeepSeek V4.1-1214:floor + subscription_harness``).
    - ``escalate``: queue structural Strangler/RSI ticket (or fail-closed when
      judge is uncertain, unavailable, or absent).
    - ``hold``: within fitted Pareto cost band OR judge rejects intervention.
    """
    band = pareto_band or fit_pareto_cost_band([record])
    succeeded = _is_successful_record(record)
    costs = _extract_cost_vector(record)

    excess_reasons: list[str] = []
    if costs["retries"] > band.retries_p75:
        excess_reasons.append(f"retries:{costs['retries']:.1f}>{band.retries_p75:.1f}")
    if costs["turns"] > band.turns_p75:
        excess_reasons.append(f"turns:{costs['turns']:.1f}>{band.turns_p75:.1f}")
    if costs["tokens"] > band.tokens_p75:
        excess_reasons.append(f"tokens:{costs['tokens']:.0f}>{band.tokens_p75:.0f}")
    if costs["redundant_cmds"] > band.redundant_cmds_p75:
        excess_reasons.append(
            f"redundant_cmds:{costs['redundant_cmds']:.1f}>{band.redundant_cmds_p75:.1f}"
        )
    if costs["escalations"] > band.escalations_p75:
        excess_reasons.append(
            f"avoidable_escalations:{costs['escalations']:.1f}>{band.escalations_p75:.1f}"
        )

    is_expensive_success = bool(succeeded and excess_reasons)
    task_id = str(record.get("task_id") or record.get("wave_id") or record.get("id") or "unknown")

    if not is_expensive_success:
        return {
            "task_id": task_id,
            "succeeded": succeeded,
            "is_expensive_success": False,
            "decision": "hold",
            "outcome": "hold",
            "recommended_action": "within_pareto_cost_band",
            "recommended_gear_profile": "hold_within_band",
            "target_pipeline": "none",
            "pareto_uplift_tiers": [],
            "excess_reasons": excess_reasons,
            "costs": costs,
            "pareto_band": band.to_dict(),
            "judge_status": "not_needed_within_band",
        }

    uplift_tiers = _build_pareto_uplift_tiers(costs, band)
    uplift_pipeline = "+".join(uplift_tiers)

    # Consequential judgment point: judge_fn MUST decide whether this expensive
    # success should be promoted to a 3-Gear Pareto Uplift pipeline (act),
    # held (hold), or escalated for structural RSI/Strangler work (escalate).
    if judge_fn is None:
        return {
            "task_id": task_id,
            "succeeded": succeeded,
            "is_expensive_success": True,
            "decision": "escalate",
            "outcome": "escalate",
            "recommended_action": "queue_structural_rsi_ticket",
            "recommended_gear_profile": "structural_rsi_escalation",
            "target_pipeline": uplift_pipeline,
            "pareto_uplift_tiers": uplift_tiers,
            "excess_reasons": excess_reasons,
            "costs": costs,
            "pareto_band": band.to_dict(),
            "judge_status": "no_judge_fail_closed",
        }

    judge_payload = {
        "task_id": task_id,
        "costs": costs,
        "pareto_band": band.to_dict(),
        "excess_reasons": excess_reasons,
        "pareto_uplift_tiers": uplift_tiers,
        "question": (
            "Can this expensive success be safely promoted to a 3-Gear Pareto Uplift "
            "pipeline (S0 + S1 Jev 1.16.0 + S2 DeepSeek V4.1-1214:floor + subscription harness)?"
        ),
    }
    try:
        verdict_raw = judge_fn(judge_payload)
    except Exception as exc:  # noqa: BLE001
        return {
            "task_id": task_id,
            "succeeded": succeeded,
            "is_expensive_success": True,
            "decision": "escalate",
            "outcome": "escalate",
            "recommended_action": "queue_structural_rsi_ticket",
            "recommended_gear_profile": "structural_rsi_escalation",
            "target_pipeline": uplift_pipeline,
            "pareto_uplift_tiers": uplift_tiers,
            "excess_reasons": excess_reasons,
            "costs": costs,
            "pareto_band": band.to_dict(),
            "judge_status": f"judge_unavailable:{type(exc).__name__}",
        }

    if not isinstance(verdict_raw, Mapping):
        return {
            "task_id": task_id,
            "succeeded": succeeded,
            "is_expensive_success": True,
            "decision": "escalate",
            "outcome": "escalate",
            "recommended_action": "queue_structural_rsi_ticket",
            "recommended_gear_profile": "structural_rsi_escalation",
            "target_pipeline": uplift_pipeline,
            "pareto_uplift_tiers": uplift_tiers,
            "excess_reasons": excess_reasons,
            "costs": costs,
            "pareto_band": band.to_dict(),
            "judge_status": "judge_invalid_verdict_type",
        }

    verdict = str(verdict_raw.get("verdict") or "").strip().lower()
    covers_goal = _parse_optional_bool(verdict_raw.get("covers_goal"))
    missing_gate = _parse_optional_bool(verdict_raw.get("missing_safety_gate"))

    if verdict in {"hold", "reject", "no", "false"} or covers_goal is False or missing_gate is True:
        decision: Decision = "hold"
        recommended_action = "hold_no_compression"
        recommended_gear_profile = "hold_no_uplift"
        target_pipeline = "none"
        result_tiers: list[str] = []
        judge_status = "judge_rejected"
    elif verdict in {"proceed", "act", "yes", "true", "approve"} and covers_goal is not False:
        decision = "act"
        recommended_action = "promote_to_three_gear_pareto_uplift"
        recommended_gear_profile = "3gear_pareto_uplift"
        target_pipeline = uplift_pipeline
        result_tiers = uplift_tiers
        judge_status = "judge_affirmed"
    else:
        decision = "escalate"
        recommended_action = "queue_structural_rsi_ticket"
        recommended_gear_profile = "structural_rsi_escalation"
        target_pipeline = uplift_pipeline
        result_tiers = uplift_tiers
        judge_status = "judge_uncertain_escalate"

    return {
        "task_id": task_id,
        "succeeded": succeeded,
        "is_expensive_success": True,
        "decision": decision,
        "outcome": decision,
        "recommended_action": recommended_action,
        "recommended_gear_profile": recommended_gear_profile,
        "target_pipeline": target_pipeline,
        "pareto_uplift_tiers": result_tiers,
        "excess_reasons": excess_reasons,
        "costs": costs,
        "pareto_band": band.to_dict(),
        "judge_status": judge_status,
    }


def _iter_jsonl_records(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    parsed = json.loads(raw)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(parsed, dict):
                    rows.append(parsed)
    except OSError:
        return []
    return rows


def scan_expensive_successes(
    ops_dir: Path | str,
    *,
    traces_path: Path | str | None = None,
    judge_fn: JudgeFn | None = None,
    records: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Scan ops cognitive traces / routing ledgers for expensive successes."""
    ops_path = Path(ops_dir)
    loaded: list[Mapping[str, Any]] = []
    if records is not None:
        loaded.extend(records)
    else:
        candidate_paths: list[Path] = []
        if traces_path is not None:
            candidate_paths.append(Path(traces_path))
        for rel in (
            "cognitive_traces.jsonl",
            "routing_ledger.jsonl",
            "traces.jsonl",
            "consolidation/wave_outcomes.jsonl",
        ):
            p = ops_path / rel
            if p.is_file() and p not in candidate_paths:
                candidate_paths.append(p)
        for p in candidate_paths:
            loaded.extend(_iter_jsonl_records(p))

    band = fit_pareto_cost_band(loaded)
    evaluations = [
        evaluate_expensive_success(rec, judge_fn=judge_fn, pareto_band=band)
        for rec in loaded
    ]
    detected = [ev for ev in evaluations if ev["is_expensive_success"]]
    counts = {
        "act": sum(1 for ev in detected if ev["decision"] == "act"),
        "escalate": sum(1 for ev in detected if ev["decision"] == "escalate"),
        "hold": sum(1 for ev in detected if ev["decision"] == "hold"),
    }
    return {
        "records_scanned": len(loaded),
        "expensive_success_count": len(detected),
        "pareto_band": band.to_dict(),
        "pareto_uplift_count": counts["act"],
        "recommended_gear_profile": "3gear_pareto_uplift",
        "decision_counts": counts,
        "findings": detected,
    }


__all__ = [
    "ParetoCostBand",
    "evaluate_expensive_success",
    "fit_pareto_cost_band",
    "scan_expensive_successes",
]
