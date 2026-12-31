"""Octopus Mesh neural routing and Byzantine quorum decision orchestrator.

Composes live Fractalpus organs into two fail-closed, receipt-emitting entrypoints:
  1. ``route_task_neural``: feature extraction -> triage -> modality routing ->
     Rev-48 compliant topology & gearing -> zero-leakage eval ledger -> outcome labeling.
  2. ``decide_quorum``: blind diverse-model quorum ballot -> outcome labeling.

Pure Python 3.10+ stdlib + local ``fractalpus`` imports. Zero ``sys.path`` mutations
and zero stubs. PEP 420 namespace package (no ``__init__.py``).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.jev_features import (
    extract_routing_context_vector,
    extract_routing_feature_vector,
    extract_topology_features,
)
from fractalpus.jev_triage_reflex import run_jev_triage_reflex
from fractalpus.modality_router import (
    ModalityAttemptResult,
    ModalityOutcome,
    ModalityRouter,
    ModalityRouteRequest,
    ModalityTier,
)
from fractalpus.octopus_mesh.ledger import emit_organ_receipt, work_allowed
from fractalpus.outcome_labels import (
    OutcomeLabel,
    normalize_outcome_label,
    reduce_outcome_labels,
)
from fractalpus.quorum_policy import (
    BallotOutcome,
    QuorumBallot,
    QuorumResult,
    Vote,
)
from fractalpus.topology_ledger import (
    ALLOWED_FEATURE_FIELDS,
    VALID_RISKS,
    LeakageError,
    append_ledger_record,
    validate_dispatch_features,
)
from fractalpus.topology_router import (
    HOSTED_JEV_MODEL_ID,
    predict_topology,
    route_topology,
)

# Resolve canonical hosted-Jev model slug without duplicating literals.
try:
    from fractalpus.routing._model_slugs import MODEL_SLUG_JEV_1_16_0 as _JEV_MODEL_SLUG
except Exception:  # noqa: BLE001
    _JEV_MODEL_SLUG = HOSTED_JEV_MODEL_ID

__all__ = [
    "QUORUM_ORGANS",
    "REV48_BANNED_TOKENS",
    "REV48_L3_MODELS",
    "REV48_L4_WORKER_MODELS",
    "ROUTE_ORGANS",
    "decide_quorum",
    "enforce_no_banned_models",
    "has_routing_input",
    "route_task_neural",
    "select_adaptive_topology",
    "validate_mesh_routing_table",
    "validate_model_allowed",
]

ROUTE_ORGANS: tuple[str, ...] = (
    "jev_features",
    "jev_triage_reflex",
    "modality_router",
    "topology_router",
    "topology_ledger",
    "outcome_labels",
)

QUORUM_ORGANS: tuple[str, ...] = (
    "quorum_policy",
    "outcome_labels",
)

REV48_BANNED_TOKENS: tuple[str, ...] = (
    "neon-xhigh",
    "carbon",
    "hydrogen",
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
)

REV48_L3_MODELS: tuple[str, ...] = (
    "gemini-helium-low",
    "gemini-helium-medium",
    "gemini-4-neon-low",
)

REV48_L4_WORKER_MODELS: tuple[str, ...] = (
    "gemini-helium-low",
    "gemini-helium-medium",
)

_DEFAULT_APPROVE_CHOICES: frozenset[str] = frozenset(
    {"APPROVE", "APPROVED", "YES", "PASS", "ACCEPT"}
)

_TOPOLOGY_EVAL_LEDGER_REL = Path(".ops") / "topology_eval_ledger.jsonl"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _new_run_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _is_banned_model(model: str) -> bool:
    norm = str(model or "").strip().lower()
    if not norm:
        return True
    return any(tok in norm for tok in REV48_BANNED_TOKENS)


def validate_model_allowed(model: str, *, tier: str = "model") -> str:
    """Validate that a model identifier is non-empty and not banned.

    Raises ``ValueError`` fail-closed if ``model`` is empty or matches any
    token in ``REV48_BANNED_TOKENS`` (case-insensitive substring match).
    """
    if _is_banned_model(model):
        raise ValueError(f"Banned model rejected for {tier}: {model!r}")
    return str(model).strip()


def _validate_peer_id(peer_id: Any, *, role: str = "peer") -> str:
    if not isinstance(peer_id, str) or not peer_id.strip():
        raise ValueError(f"Invalid {role} ID (must be non-empty string): {peer_id!r}")
    return peer_id.strip()


def _validate_route_weight(weight: Any, *, src: str, dst: str) -> float:
    if isinstance(weight, bool) or not isinstance(weight, (int, float)):
        raise ValueError(  # noqa: TRY004
            f"Invalid route weight from {src!r} to {dst!r} (must be finite non-negative number): {weight!r}"
        )
    w = float(weight)
    if math.isnan(w) or math.isinf(w) or w < 0.0:
        raise ValueError(
            f"Invalid route weight from {src!r} to {dst!r} (must be finite non-negative number): {weight!r}"
        )
    return w


def validate_mesh_routing_table(routing_table: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a mesh routing table fail-closed against structural and graph invariants.

    Accepted input shapes:
      - ``{"peers": [...], "routes": {peer: ...}}``
      - ``{peer: {target: weight, ...}}``
      - ``{peer: {"routes": {target: weight, ...} | [target, ...]}}``
      - ``{peer: [target, ...]}``

    Raises ``ValueError`` on non-Mapping or empty input/peer set, non-string or
    empty peer IDs, orphan target references, invalid weights (empty, non-numeric,
    boolean, negative, NaN, or Inf), self-loops, or any directed routing cycle
    detected via 3-color DFS.
    """
    if not isinstance(routing_table, Mapping) or not routing_table:
        raise ValueError("routing_table must be a non-empty Mapping")

    if "peers" in routing_table and "routes" in routing_table:
        raw_peers = routing_table["peers"]
        raw_routes = routing_table["routes"]
        if not isinstance(raw_peers, Sequence) or isinstance(raw_peers, (str, bytes)) or not raw_peers:
            raise ValueError("routing_table['peers'] must be a non-empty sequence")
        if not isinstance(raw_routes, Mapping):
            raise ValueError("routing_table['routes'] must be a Mapping")
        peers: set[str] = {_validate_peer_id(p, role="peer") for p in raw_peers}
        route_map: Mapping[Any, Any] = raw_routes
        for src in route_map:
            src_id = _validate_peer_id(src, role="source peer")
            if src_id not in peers:
                raise ValueError(f"Unknown source peer not in declared peer set: {src_id!r}")
    else:
        peers = {_validate_peer_id(k, role="peer") for k in routing_table}
        route_map = routing_table

    if not peers:
        raise ValueError("routing_table must declare at least one peer")

    normalized: dict[str, dict[str, float]] = {p: {} for p in sorted(peers)}
    edge_count = 0

    for raw_src, raw_targets in route_map.items():
        src = _validate_peer_id(raw_src, role="source peer")
        if isinstance(raw_targets, Mapping) and "routes" in raw_targets:
            targets_obj = raw_targets["routes"]
        else:
            targets_obj = raw_targets

        if isinstance(targets_obj, Mapping):
            for raw_dst, raw_weight in targets_obj.items():
                dst = _validate_peer_id(raw_dst, role="target peer")
                if dst not in peers:
                    raise ValueError(
                        f"Orphan target peer {dst!r} referenced by {src!r} is not in declared peer set"
                    )
                if dst == src:
                    raise ValueError(f"Self-loop detected on peer {src!r}")
                if raw_weight is None or (isinstance(raw_weight, str) and not raw_weight.strip()):
                    raise ValueError(
                        f"Empty route weight from {src!r} to {dst!r}: {raw_weight!r}"
                    )
                w = _validate_route_weight(raw_weight, src=src, dst=dst)
                normalized[src][dst] = w
                edge_count += 1
        elif isinstance(targets_obj, Sequence) and not isinstance(targets_obj, (str, bytes)):
            for raw_dst in targets_obj:
                dst = _validate_peer_id(raw_dst, role="target peer")
                if dst not in peers:
                    raise ValueError(
                        f"Orphan target peer {dst!r} referenced by {src!r} is not in declared peer set"
                    )
                if dst == src:
                    raise ValueError(f"Self-loop detected on peer {src!r}")
                if dst not in normalized[src]:
                    normalized[src][dst] = 1.0
                    edge_count += 1
        else:
            raise ValueError(  # noqa: TRY004
                f"Invalid route entries for peer {src!r}: expected Mapping or Sequence, got {type(targets_obj).__name__}"
            )

    # 3-color DFS cycle detection: 0 = white (unvisited), 1 = gray (visiting), 2 = black (done)
    color: dict[str, int] = {p: 0 for p in normalized}

    def _dfs(node: str) -> None:
        color[node] = 1
        for nxt in normalized[node]:
            nxt_color = color[nxt]
            if nxt_color == 1:
                raise ValueError(f"Directed routing cycle detected involving {node!r} -> {nxt!r}")
            if nxt_color == 0:
                _dfs(nxt)
        color[node] = 2

    for peer in normalized:
        if color[peer] == 0:
            _dfs(peer)

    return {
        "valid": True,
        "peer_count": len(peers),
        "edge_count": edge_count,
        "normalized_routes": normalized,
    }


_MODEL_OVERRIDE_FIELDS: tuple[str, ...] = (
    "model",
    "l0_model",
    "l1_model",
    "l2_model",
    "l3_model",
    "l4_model",
    "worker_model",
)


def _find_banned_model_overrides(task: Mapping[str, Any]) -> list[str]:
    """Return descriptions of any banned model overrides present in ``task``."""
    rejected: list[str] = []
    for field in _MODEL_OVERRIDE_FIELDS:
        if field in task and task[field] is not None and _is_banned_model(str(task[field])):
            rejected.append(f"{field}={task[field]!r}")
    models_map = task.get("models")
    if isinstance(models_map, Mapping):
        for tier_key, model_val in models_map.items():
            if model_val is not None and _is_banned_model(str(model_val)):
                rejected.append(f"models.{tier_key}={model_val!r}")
    return rejected


def enforce_no_banned_models(task: Mapping[str, Any]) -> None:
    """Fail-closed check across all model override fields in ``task``."""
    for field in _MODEL_OVERRIDE_FIELDS:
        if field in task and task[field] is not None:
            validate_model_allowed(str(task[field]), tier=field)
    models_map = task.get("models")
    if isinstance(models_map, Mapping):
        for tier_key, model_val in models_map.items():
            if model_val is not None:
                validate_model_allowed(str(model_val), tier=f"models.{tier_key}")


def _parse_int_or_len(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (list, tuple, set, frozenset)):
        return len(value)
    if isinstance(value, (int, float)):
        return max(0, int(value))
    return 0


def _evaluate_blast_radius(raw: Any) -> tuple[str | float, bool]:
    if isinstance(raw, bool) or raw is None:
        return "low", False
    if isinstance(raw, (int, float)):
        score = max(0.0, min(1.0, float(raw)))
        return round(score, 6), score >= 0.65
    label = str(raw).strip().lower()
    if label in {"high", "critical"}:
        return label, True
    if label in {"low", "medium"}:
        return label, False
    return label or "low", False


def _evaluate_historical_outcomes(task: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    raw = task.get("historical_outcomes")
    if raw is None:
        raw = task.get("history_receipts")

    reasons: list[str] = []
    if isinstance(raw, Mapping):
        raw_rate = raw.get("failure_rate", 0.0)
        failure_rate = (
            float(raw_rate)
            if isinstance(raw_rate, (int, float)) and not isinstance(raw_rate, bool)
            else 0.0
        )
        recent_failures = _parse_int_or_len(raw.get("recent_failures", 0))
        prior_sniper_failure = bool(raw.get("prior_sniper_failure", False))
        if failure_rate >= 0.35:
            reasons.append(f"historical_failure_rate={failure_rate:.3f}>=0.35")
        if recent_failures >= 2:
            reasons.append(f"recent_failures={recent_failures}>=2")
        if prior_sniper_failure:
            reasons.append("prior_sniper_1hop_failure")
        return (
            {
                "count": _parse_int_or_len(raw.get("count", 0)),
                "failure_rate": round(failure_rate, 6),
                "recent_failures": recent_failures,
                "prior_sniper_failure": prior_sniper_failure,
            },
            reasons,
        )

    if isinstance(raw, (list, tuple)):
        total = 0
        failures = 0
        prior_sniper_failure = False
        for entry in raw:
            if not isinstance(entry, Mapping):
                continue
            total += 1
            outcome = str(entry.get("outcome") or entry.get("status") or "").strip().lower()
            ok_flag = entry.get("ok")
            is_failure = (ok_flag is False) or outcome in {
                "fail",
                "failed",
                "failure",
                "error",
                "unsound",
                "rejected",
            }
            if is_failure:
                failures += 1
                if str(entry.get("topology") or "").strip().lower() == "sniper_1hop":
                    prior_sniper_failure = True
        failure_rate = (failures / total) if total > 0 else 0.0
        if failure_rate >= 0.35:
            reasons.append(f"historical_failure_rate={failure_rate:.3f}>=0.35")
        if failures >= 2:
            reasons.append(f"recent_failures={failures}>=2")
        if prior_sniper_failure:
            reasons.append("prior_sniper_1hop_failure")
        return (
            {
                "count": total,
                "failure_rate": round(failure_rate, 6),
                "recent_failures": failures,
                "prior_sniper_failure": prior_sniper_failure,
            },
            reasons,
        )

    return (
        {
            "count": 0,
            "failure_rate": 0.0,
            "recent_failures": 0,
            "prior_sniper_failure": False,
        },
        reasons,
    )


def select_adaptive_topology(
    task: Mapping[str, Any],
    *,
    topo_features: Mapping[str, float],
    risk_tier: str,
    base_topology: str | None = None,
) -> dict[str, Any]:
    """Select ``sniper_1hop`` vs ``heterogeneous_4tier`` from intelligence signals only.

    Zero file-count cutoffs: ``file_count`` / ``len(files)`` is never used to block
    ``sniper_1hop`` eligibility.
    """
    raw_coupling = task.get("coupling_score")
    if isinstance(raw_coupling, (int, float)) and not isinstance(raw_coupling, bool):
        coupling_score = float(raw_coupling)
    else:
        coupling_score = float(topo_features.get("coupling_score", 0.0))
    if not math.isfinite(coupling_score):
        raise ValueError(f"coupling_score must be finite, got {coupling_score!r}")

    shared_contracts = _parse_int_or_len(task.get("shared_contracts", 0))
    cross_subsystem_deps = _parse_int_or_len(
        task.get("cross_subsystem_dependencies")
        if task.get("cross_subsystem_dependencies") is not None
        else task.get("cross_subsystem_deps", 0)
    )
    blast_radius_val, high_blast_radius = _evaluate_blast_radius(task.get("blast_radius"))
    risk_norm = str(risk_tier or "low").strip().lower()
    high_risk = risk_norm in {"high", "critical"}
    history_summary, history_reasons = _evaluate_historical_outcomes(task)

    rationale: list[str] = []
    if coupling_score >= 0.45:
        rationale.append(f"coupling_score={coupling_score:.3f}>=0.45")
    if shared_contracts >= 1:
        rationale.append(f"shared_contracts={shared_contracts}>=1")
    if cross_subsystem_deps >= 1:
        rationale.append(f"cross_subsystem_dependencies={cross_subsystem_deps}>=1")
    if high_blast_radius:
        rationale.append(f"high_blast_radius={blast_radius_val}")
    if high_risk:
        rationale.append(f"high_risk_tier={risk_norm}")
    rationale.extend(history_reasons)

    sniper_eligible = len(rationale) == 0
    if sniper_eligible:
        topology_choice = "sniper_1hop"
        rationale.append("low_coupling_low_blast_radius_clean_history")
    else:
        topology_choice = "heterogeneous_4tier"

    return {
        "topology_choice": topology_choice,
        "sniper_eligible": sniper_eligible,
        "base_topology": base_topology,
        "rationale": rationale,
        "signals": {
            "coupling_score": round(coupling_score, 6),
            "shared_contracts": shared_contracts,
            "cross_subsystem_dependencies": cross_subsystem_deps,
            "blast_radius": blast_radius_val,
            "risk_tier": risk_norm,
            "historical_outcomes": history_summary,
        },
        "file_count_cutoff_used": False,
    }


def _select_rev48_gearing(
    task: Mapping[str, Any],
    *,
    risk_tier: str,
    cognitive_depth: float,
    topology_arm: str,
) -> dict[str, Any]:
    """Select Rev-48 compliant gear and per-tier model assignments.

    Guarantees:
      - No banned models appear in any tier.
      - L3 is strictly within ``gemini-helium-low..gemini-4-neon-low``.
      - L4/worker is strictly within ``gemini-helium-low..gemini-helium-medium``.
    """
    if task.get("strict_model_policy"):
        enforce_no_banned_models(task)
    risk_norm = str(risk_tier or "low").strip().lower()
    high_complexity = (
        risk_norm in {"high", "critical"}
        or cognitive_depth >= 0.70
        or topology_arm == "heterogeneous_4tier"
    )
    medium_complexity = risk_norm == "medium" or cognitive_depth >= 0.45

    if high_complexity:
        gear = "high"
        l3_model = "gemini-4-neon-low"
        l4_model = "gemini-helium-medium"
        l2_model = "gemini-4-neon-medium"
        l1_model = "gemini-helium-high"
        l0_model = "gemini-4-neon-high"
    elif medium_complexity:
        gear = "cruise"
        l3_model = "gemini-helium-medium"
        l4_model = "gemini-helium-medium"
        l2_model = "gemini-helium-medium"
        l1_model = "gemini-helium-high"
        l0_model = "gemini-4-neon-high"
    else:
        gear = "eco"
        l3_model = "gemini-helium-low"
        l4_model = "gemini-helium-low"
        l2_model = "gemini-helium-medium"
        l1_model = "gemini-helium-high"
        l0_model = "gemini-helium-medium"

    # Optionally honor caller-requested level/model override only if Rev-48 legal.
    requested_l3 = task.get("l3_model")
    if (
        isinstance(requested_l3, str)
        and not _is_banned_model(requested_l3)
        and requested_l3.strip() in REV48_L3_MODELS
    ):
        l3_model = requested_l3.strip()

    requested_worker = task.get("worker_model") or task.get("l4_model")
    if (
        isinstance(requested_worker, str)
        and not _is_banned_model(requested_worker)
        and requested_worker.strip() in REV48_L4_WORKER_MODELS
    ):
        l4_model = requested_worker.strip()

    tier_models = {
        "l0": l0_model,
        "l1": l1_model,
        "l2": l2_model,
        "l3": l3_model,
        "l4": l4_model,
        "worker": l4_model,
    }

    for tier_name, model_name in tier_models.items():
        if _is_banned_model(model_name):
            raise ValueError(f"Rev-48 violation: banned model {model_name!r} selected for {tier_name}")

    if tier_models["l3"] not in REV48_L3_MODELS:
        tier_models["l3"] = "gemini-helium-medium"
    if tier_models["l4"] not in REV48_L4_WORKER_MODELS:
        tier_models["l4"] = "gemini-helium-medium"
        tier_models["worker"] = "gemini-helium-medium"

    return {
        "gear": gear,
        "policy": "rev48",
        "l0": tier_models["l0"],
        "l1": tier_models["l1"],
        "l2": tier_models["l2"],
        "l3": tier_models["l3"],
        "l4": tier_models["l4"],
        "worker": tier_models["worker"],
        "banned_models_checked": True,
        "l3_allowed_range": list(REV48_L3_MODELS),
        "l4_worker_allowed_range": list(REV48_L4_WORKER_MODELS),
    }


def _build_dispatch_features(
    task: Mapping[str, Any],
    topo_features: Mapping[str, float],
    risk_tier: str,
) -> dict[str, Any]:
    """Build strictly allowed zero-leakage dispatch-time features dict."""
    raw_files = task.get("files")
    if isinstance(raw_files, (list, tuple, set)):
        file_count = len(raw_files)
    elif isinstance(raw_files, int) and not isinstance(raw_files, bool) and raw_files >= 0:
        file_count = raw_files
    elif isinstance(task.get("file_count"), (int, float)) and not isinstance(
        task.get("file_count"), bool
    ):
        file_count = max(0, int(task["file_count"]))
    else:
        file_count = max(1, round(float(topo_features.get("file_count", 0.05)) * 20.0))

    raw_sc = task.get("shared_contracts")
    if isinstance(raw_sc, (int, float)) and not isinstance(raw_sc, bool):
        shared_contracts = max(0, int(raw_sc))
    else:
        shared_contracts = round(float(topo_features.get("coupling_score", 0.0)) * 3.0)

    raw_pa = task.get("prior_art_hit")
    prior_art_hit = bool(raw_pa) if isinstance(raw_pa, bool) else False

    raw_steps = task.get("estimated_steps")
    if isinstance(raw_steps, (int, float)) and not isinstance(raw_steps, bool):
        estimated_steps = max(0, int(raw_steps))
    else:
        estimated_steps = max(
            1, round(10 + 30 * float(topo_features.get("cognitive_depth", 0.35)))
        )

    if task.get("strict_model_policy"):
        enforce_no_banned_models(task)
    risk_norm = str(risk_tier or "low").strip().lower()
    if risk_norm == "critical":
        risk_norm = "high"
    if risk_norm not in VALID_RISKS:
        risk_norm = "low"

    candidate = {
        "files": file_count,
        "shared_contracts": shared_contracts,
        "prior_art_hit": prior_art_hit,
        "estimated_steps": estimated_steps,
        "risk": risk_norm,
    }
    return {k: v for k, v in candidate.items() if k in ALLOWED_FEATURE_FIELDS}


def _route_modality_deterministic(
    task: Mapping[str, Any],
    run_execution_id: str,
) -> dict[str, Any]:
    """Execute deterministic-first modality routing via ``ModalityRouter``."""
    requested_raw = str(task.get("modality") or ModalityTier.CLI_API.value).strip().lower()
    tier_lookup = {tier.value: tier for tier in ModalityTier}
    target_tier = tier_lookup.get(requested_raw, ModalityTier.CLI_API)

    tier_order = list(ModalityTier)
    target_idx = tier_order.index(target_tier)

    def _make_adapter(tier: ModalityTier, idx: int):
        def _adapter(req: ModalityRouteRequest) -> ModalityAttemptResult:
            if idx < target_idx:
                return ModalityAttemptResult(
                    tier=tier,
                    outcome=ModalityOutcome.DECLINED,
                    reason=f"task_requires_{target_tier.value}",
                    latency_ms=0.05,
                    cost_units=0.0,
                )
            return ModalityAttemptResult(
                tier=tier,
                outcome=ModalityOutcome.SUCCESS,
                payload={
                    "task_id": req.task_id,
                    "action": req.action,
                    "selected_tier": tier.value,
                },
                reason=f"matched_requested_tier_{tier.value}",
                latency_ms=0.1,
                cost_units=0.0 if tier == ModalityTier.CLI_API else 1.0,
            )

        return _adapter

    adapters = {tier: _make_adapter(tier, idx) for idx, tier in enumerate(tier_order)}
    router = ModalityRouter(adapters=adapters)
    request = ModalityRouteRequest(
        task_id=str(task.get("task_id") or run_execution_id),
        action=str(task.get("action") or "route_task_neural"),
        params={"modality_hint": requested_raw},
        allow_system2_fallback=bool(task.get("allow_system2_fallback", True)),
        metadata={"run_execution_id": run_execution_id},
    )
    receipt = router.route(request)
    return receipt.to_dict()


def _emit_organ(
    repo_root: Path,
    run_execution_id: str,
    capability_id: str,
    *,
    effective: bool,
    outcome_label: str,
    latency_ms: float,
    detail: dict[str, Any],
) -> dict[str, Any]:
    """Emit canonical ledger events with a unique per-organ ``execution_id``."""
    per_organ_exec_id = f"{run_execution_id}:{capability_id}"
    return emit_organ_receipt(
        repo_root,
        capability_id=capability_id,
        execution_id=per_organ_exec_id,
        effective=effective,
        outcome_label=outcome_label,
        evidence=detail,
        detail={"run_execution_id": run_execution_id, **({} if effective else detail)},
        latency_ms=round(max(0.0, float(latency_ms)), 4),
        kind="organ",
    )


def _emit_mesh_decision_effect(
    organ_id: str,
    *,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    phase: str = "bus_pre_dispatch",
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    latency_ms: float = 0.0,
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    ops_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit fail-open DecisionContractV1/DecisionEffectV1 telemetry."""
    if consumer_id == organ_id:
        return None
    try:
        from fractalpus.octopus_ledger import emitter as _ledger_emitter
    except Exception:  # noqa: BLE001
        return None
    try:
        raw_prov = provenance.strip() if isinstance(provenance, str) else ""
        canonical_prov = (
            raw_prov
            if raw_prov in ("live_execution", "dry_run", "synthetic_test")
            else "synthetic_test"
        )
        eff_flag = bool(effective and not crashed)
        emit_fn = getattr(_ledger_emitter, "emit_decision_effect", None)
        if callable(emit_fn):
            return emit_fn(
                organ_id,
                consumer_id=consumer_id,
                activation_mechanism=activation_mechanism,
                before=before,
                after=after,
                receipt_id=receipt_id,
                phase=phase,
                effective=eff_flag,
                crashed=bool(crashed),
                provenance=canonical_prov,
                latency_ms=latency_ms,
                tokens_saved_est=tokens_saved_est,
                cost_usd_saved=cost_usd_saved,
                ops_dir=ops_dir,
                repo_root=repo_root,
                execution_id=execution_id,
                detail=detail,
            )
        record_fn = getattr(_ledger_emitter, "record_organ_activation", None)
        if not callable(record_fn):
            return None
        eff_ops = (
            Path(ops_dir)
            if ops_dir is not None
            else (Path(repo_root) / ".ops" if repo_root is not None else None)
        )
        decision_contract = {
            "schema_version": "DecisionContractV1",
            "producer_id": organ_id,
            "identified_consumer": consumer_id,
            "activation_mechanism": activation_mechanism,
            "default_on": True,
        }
        decision_effect = {
            "schema_version": "DecisionEffectV1",
            "producer_id": organ_id,
            "claimed_state": "EFFECTIVE" if eff_flag else "INVOKED",
            "provenance": canonical_prov,
            "crash_count": 1 if crashed else 0,
            "behavioral_delta": {
                "changed": eff_flag,
                "before": str(before),
                "after": str(after),
                "receipt_id": str(receipt_id),
            },
        }
        return record_fn(
            organ_id,
            phase=phase,
            invoked=True,
            effective=eff_flag,
            latency_ms=latency_ms,
            tokens_saved_est=tokens_saved_est,
            cost_usd_saved=cost_usd_saved,
            detail=detail,
            ops_dir=eff_ops,
            execution_id=execution_id,
            provenance=canonical_prov,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
    except Exception:  # noqa: BLE001
        return None


def has_routing_input(task: Mapping[str, Any]) -> bool:
    """Distinguish a task or file workload from IDs and routing controls alone."""
    for field in ("task", "title", "description", "pr_body", "action", "prompt"):
        value = task.get(field)
        if isinstance(value, str) and value.strip():
            return True
    files = task.get("files")
    if isinstance(files, (list, tuple, set)):
        return any(isinstance(f, (str, Path)) and str(f).strip() for f in files)
    count = task.get("file_count", files)
    return type(count) is int and count > 0


def route_task_neural(
    task_spec: dict[str, Any],
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Route a task through the full Octopus Mesh neural pipeline with receipts.

    Organs invoked (each with a unique per-organ ``execution_id``):
      ``["jev_features", "jev_triage_reflex", "modality_router",
         "topology_router", "topology_ledger", "outcome_labels"]``
    """
    if not isinstance(task_spec, Mapping):
        raise TypeError(f"task_spec must be a dict/mapping, got {type(task_spec).__name__}")

    task = dict(task_spec)
    if task.get("strict_model_policy"):
        enforce_no_banned_models(task)
    rejected_model_overrides = _find_banned_model_overrides(task)
    t_route_start = time.perf_counter()
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    eligible = has_routing_input(task) and work_allowed(root, task)
    run_execution_id = _new_run_id("nr")
    ledger_events: list[dict[str, Any]] = []
    organ_labels: list[str] = []
    organs_invoked: list[str] = []

    # 1. jev_features
    t0 = time.perf_counter()
    topo_features = extract_topology_features(task)
    feature_vec = extract_routing_feature_vector(task)
    context_vec = extract_routing_context_vector(task)
    feat_latency_ms = (time.perf_counter() - t0) * 1000.0
    features_payload: dict[str, Any] = {
        "topology_features": topo_features,
        "feature_vector": feature_vec.to_dict(),
        "context_vector": [round(float(v), 6) for v in context_vec],
    }
    organs_invoked.append("jev_features")
    feat_effective = eligible and bool(topo_features and context_vec)
    feat_label = OutcomeLabel.SOUND.value if feat_effective else OutcomeLabel.UNOBSERVED.value
    organ_labels.append(feat_label)
    ledger_events.append(
        _emit_organ(
            root,
            run_execution_id,
            "jev_features",
            effective=feat_effective,
            outcome_label=feat_label,
            latency_ms=feat_latency_ms,
            detail={
                "cognitive_depth": topo_features["cognitive_depth"],
                "coupling_score": topo_features["coupling_score"],
                "file_count_norm": topo_features["file_count"],
            },
        )
    )

    # 2. jev_triage_reflex (strict Hosted-Jev Honesty)
    t0 = time.perf_counter()
    force_offline = not eligible or bool(task.get("offline", False))
    explicit_live = bool(task.get("live_jev", False))
    has_api_key = bool(
        os.environ.get("JEV_API_KEY") or os.environ.get("TYPESAFE_API_KEY")
    )
    should_call_live = (not force_offline) and (explicit_live or has_api_key)

    raw_files_arg = task.get("files")
    triage_files: list[str] | None = None if eligible else []
    if eligible and isinstance(raw_files_arg, (list, tuple)):
        triage_files = [str(f) for f in raw_files_arg]

    pr_body = str(
        task.get("pr_body") or task.get("description") or task.get("title") or task.get("task") or ""
    )
    try:
        report = run_jev_triage_reflex(
            repo_root=root,
            files=triage_files,
            pr_body=pr_body,
            model=_JEV_MODEL_SLUG,
            live=should_call_live,
            force_live=bool(task.get("force_live_jev", False)) and not force_offline,
            offline=not should_call_live,
        )
        triage_payload = report.to_dict()
        risk_tier = str(report.risk_tier or feature_vec.risk_tier or "low").lower()
        triage_effective = eligible and bool(report.risk_tier and report.verdict)
        triage_label = OutcomeLabel.SOUND.value if triage_effective else OutcomeLabel.UNOBSERVED.value
        verified = (
            should_call_live
            and report.live_verified is True
            and report.receipt_verified is True
            and report.jev_status == "ok"
            and bool(report.call_id)
            and bool(re.fullmatch(r"[0-9a-f]{64}", report.ledger_sha256 or ""))
        )
        triage_payload["live_verified"] = verified
        if verified:
            jev_receipt: dict[str, Any] = {
                "jev_mode": "hosted_api",
                "model": report.jev_model,
                "live_verified": True,
                "cost_provenance": "hosted_api_receipt",
                "jev_status": report.jev_status,
                "call_id": report.call_id,
                "input_sha256": report.input_sha256,
                "response_sha256": report.response_sha256,
                "ledger_sha256": report.ledger_sha256,
                "receipt_verified": report.receipt_verified,
                "jev_latency_ms": report.jev_latency_ms,
            }
        else:
            jev_receipt = {
                "jev_mode": "deterministic_local_fallback",
                "model": _JEV_MODEL_SLUG,
                "live_verified": False,
                "cost_provenance": "deterministic_rule",
                "jev_status": report.jev_status,
                "reason": (
                    "offline_or_unconfigured"
                    if not should_call_live
                    else "hosted_jev_not_live_verified"
                ),
            }
    except Exception as exc:  # noqa: BLE001
        risk_tier = str(feature_vec.risk_tier or "low").lower()
        triage_effective = False
        triage_label = OutcomeLabel.UNOBSERVED.value
        triage_payload = {
            "verdict": "WARN",
            "risk_tier": risk_tier,
            "jev_status": "fallback_after_error",
            "live_verified": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
        jev_receipt = {
            "jev_mode": "deterministic_local_fallback",
            "model": _JEV_MODEL_SLUG,
            "live_verified": False,
            "cost_provenance": "deterministic_rule",
            "jev_status": "fallback_after_error",
            "reason": f"{type(exc).__name__}: {exc}",
        }

    triage_latency_ms = (time.perf_counter() - t0) * 1000.0
    organs_invoked.append("jev_triage_reflex")
    organ_labels.append(triage_label)
    ledger_events.append(
        _emit_organ(
            root,
            run_execution_id,
            "jev_triage_reflex",
            effective=triage_effective,
            outcome_label=triage_label,
            latency_ms=triage_latency_ms,
            detail={
                "jev_mode": jev_receipt["jev_mode"],
                "live_verified": jev_receipt["live_verified"],
                "cost_provenance": jev_receipt["cost_provenance"],
                "risk_tier": risk_tier,
            },
        )
    )

    # 3. modality_router
    t0 = time.perf_counter()
    modality_payload = _route_modality_deterministic(task, run_execution_id)
    mod_latency_ms = (time.perf_counter() - t0) * 1000.0
    mod_effective = eligible and modality_payload.get("success") is True and bool(
        modality_payload.get("modality_selected")
    )
    mod_label = OutcomeLabel.SOUND.value if mod_effective else OutcomeLabel.UNOBSERVED.value
    organs_invoked.append("modality_router")
    organ_labels.append(mod_label)
    ledger_events.append(
        _emit_organ(
            root,
            run_execution_id,
            "modality_router",
            effective=mod_effective,
            outcome_label=mod_label,
            latency_ms=mod_latency_ms,
            detail={
                "modality_selected": modality_payload.get("modality_selected"),
                "hit_or_miss": modality_payload.get("hit_or_miss"),
                "fallback_to_system2": modality_payload.get("fallback_to_system2"),
            },
        )
    )

    # 4. topology_router (Rev-48 compliant topology & gearing)
    t0 = time.perf_counter()
    topo_decision = route_topology(task, use_jev=True)
    dispatch_features_raw = _build_dispatch_features(task, topo_features, risk_tier)
    dispatch_pred = predict_topology(dispatch_features_raw)
    adaptive_topology = select_adaptive_topology(
        task,
        topo_features=topo_features,
        risk_tier=risk_tier,
        base_topology=topo_decision.topology,
    )
    gearing_payload = _select_rev48_gearing(
        task,
        risk_tier=risk_tier,
        cognitive_depth=float(topo_features["cognitive_depth"]),
        topology_arm=adaptive_topology["topology_choice"],
    )
    topology_payload: dict[str, Any] = {
        "decision": topo_decision.to_dict(),
        "dispatch_prediction": dispatch_pred,
        "adaptive_topology": adaptive_topology,
    }
    topo_latency_ms = (time.perf_counter() - t0) * 1000.0
    organs_invoked.append("topology_router")
    topo_effective = eligible and bool(topo_decision.topology and dispatch_pred.get("topology"))
    topo_label = OutcomeLabel.SOUND.value if topo_effective else OutcomeLabel.UNOBSERVED.value
    organ_labels.append(topo_label)
    ledger_events.append(
        _emit_organ(
            root,
            run_execution_id,
            "topology_router",
            effective=topo_effective,
            outcome_label=topo_label,
            latency_ms=topo_latency_ms,
            detail={
                "topology": topo_decision.topology,
                "dag_shape": topo_decision.dag_shape,
                "gear": gearing_payload["gear"],
                "l3_model": gearing_payload["l3"],
                "l4_model": gearing_payload["l4"],
            },
        )
    )

    # 5. topology_ledger (strict zero-leakage validation + append)
    t0 = time.perf_counter()
    eval_ledger_path = root / _TOPOLOGY_EVAL_LEDGER_REL
    tl_effective = False
    tl_label = OutcomeLabel.UNOBSERVED.value
    tl_detail: dict[str, Any] = {"ledger_path": str(eval_ledger_path)}
    try:
        clean_dispatch_features = validate_dispatch_features(
            dispatch_features_raw,
            context="neural_routing.route_task_neural",
        )
        ledger_record = {
            "execution_id": run_execution_id,
            "task_id": str(task.get("task_id") or run_execution_id),
            "timestamp_utc": _utc_now_iso(),
            "features": clean_dispatch_features,
            "predicted_topology": dispatch_pred["topology"],
            "arm_topology": topo_decision.topology,
            "gear": gearing_payload["gear"],
            "jev_mode": jev_receipt["jev_mode"],
        }
        if topo_effective:
            appended = append_ledger_record(
                eval_ledger_path,
                ledger_record,
                feature_key="features",
                context="neural_routing.topology_ledger",
            )
            tl_effective = appended == ledger_record
            tl_label = OutcomeLabel.SOUND.value if tl_effective else OutcomeLabel.UNSOUND.value
            tl_detail["predicted_topology"] = dispatch_pred["topology"]
    except (LeakageError, ValueError, OSError) as exc:
        tl_effective = False
        tl_label = OutcomeLabel.UNSOUND.value
        tl_detail["error"] = f"{type(exc).__name__}: {exc}"

    tl_latency_ms = (time.perf_counter() - t0) * 1000.0
    organs_invoked.append("topology_ledger")
    organ_labels.append(tl_label)
    ledger_events.append(
        _emit_organ(
            root,
            run_execution_id,
            "topology_ledger",
            effective=tl_effective,
            outcome_label=tl_label,
            latency_ms=tl_latency_ms,
            detail=tl_detail,
        )
    )

    # 6. outcome_labels (conservative lattice reduction: UNSOUND > UNOBSERVED > SOUND)
    t0 = time.perf_counter()
    final_label_enum = reduce_outcome_labels(organ_labels)
    final_label = normalize_outcome_label(final_label_enum).value
    ol_latency_ms = (time.perf_counter() - t0) * 1000.0
    organs_invoked.append("outcome_labels")
    ledger_events.append(
        _emit_organ(
            root,
            run_execution_id,
            "outcome_labels",
            effective=eligible and final_label == OutcomeLabel.SOUND.value,
            outcome_label=final_label,
            latency_ms=ol_latency_ms,
            detail={
                "reduced_from": list(organ_labels),
                "outcome_label": final_label,
            },
        )
    )

    ok = final_label != OutcomeLabel.UNSOUND.value and mod_effective and tl_effective
    _emit_mesh_decision_effect(
        "fractalpus.octopus_mesh.neural_routing",
        consumer_id="bus_pre_dispatch.neural_routing_consumer",
        activation_mechanism="bus_pre_dispatch:octopus_mesh.neural_routing.route_task_neural",
        before=f"task:{task.get('task_id') or run_execution_id}:unrouted",
        after=f"topology:{topo_decision.topology}:gear:{gearing_payload['gear']}:label:{final_label}",
        receipt_id=run_execution_id,
        phase="bus_pre_dispatch",
        effective=bool(eligible and ok and final_label == OutcomeLabel.SOUND.value),
        provenance="dry_run" if task.get("dry_run") else "live_execution",
        latency_ms=round(max(0.0, (time.perf_counter() - t_route_start) * 1000.0), 4),
        repo_root=root,
        execution_id=f"{run_execution_id}:neural_routing_decision",
        detail={
            "route_execution_id": run_execution_id,
            "eligible": bool(eligible),
            "outcome_label": final_label,
            "topology": topo_decision.topology,
            "gear": gearing_payload["gear"],
        },
    )
    receipt_body: dict[str, Any] = {
        "receipt_id": run_execution_id,
        "timestamp_utc": _utc_now_iso(),
        "topology_choice": adaptive_topology["topology_choice"],
        "sniper_eligible": adaptive_topology["sniper_eligible"],
        "rationale": adaptive_topology["rationale"],
        "signals": adaptive_topology["signals"],
        "file_count_cutoff_used": False,
        "modality_route": {
            "selected": modality_payload.get("modality_selected"),
            "fallback_to_system2": modality_payload.get("fallback_to_system2", False),
        },
        "gearing": {
            "gear": gearing_payload["gear"],
            "l0": gearing_payload["l0"],
            "l1": gearing_payload["l1"],
            "l2": gearing_payload["l2"],
            "l3": gearing_payload["l3"],
            "worker": gearing_payload["worker"],
        },
        "banned_models_enforced": True,
        "rejected_model_overrides": rejected_model_overrides,
    }
    receipt_sha256 = hashlib.sha256(
        json.dumps(receipt_body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    routing_receipt = {**receipt_body, "receipt_sha256": receipt_sha256}

    return {
        "ok": ok,
        "execution_id": run_execution_id,
        "features": features_payload,
        "triage": triage_payload,
        "modality": modality_payload,
        "topology": topology_payload,
        "gearing": gearing_payload,
        "routing_receipt": routing_receipt,
        "jev_receipt": jev_receipt,
        "outcome_label": final_label,
        "organs_invoked": organs_invoked,
        "ledger_events": ledger_events,
    }


def _quorum_result_to_dict(
    qr: QuorumResult | None,
    *,
    proposal_id: str,
    rejected_votes: list[dict[str, Any]],
    extra_reason: str | None = None,
) -> dict[str, Any]:
    if qr is None:
        return {
            "proposal_id": proposal_id,
            "outcome": BallotOutcome.ESCALATE.value,
            "winner": None,
            "tallies": {},
            "reason": extra_reason or "ballot_failed_closed",
            "model_families": [],
            "rejected_votes": rejected_votes,
        }
    return {
        "proposal_id": proposal_id,
        "outcome": qr.outcome.value,
        "winner": qr.winner,
        "tallies": dict(qr.tallies),
        "reason": extra_reason or qr.reason,
        "model_families": sorted(qr.model_families),
        "rejected_votes": rejected_votes,
    }


def decide_quorum(
    proposal: dict[str, Any],
    votes: list[dict[str, Any]],
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Evaluate a diverse-model quorum ballot fail-closed with ledger receipts."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    run_execution_id = _new_run_id("nq")
    ledger_events: list[dict[str, Any]] = []

    proposal_map = proposal if isinstance(proposal, Mapping) else {}
    proposal_id = str(proposal_map.get("proposal_id") or proposal_map.get("id") or run_execution_id)
    proposer_id = proposal_map.get("proposer_id", "")
    tier = re.sub(r"[-_\s]", "", str(proposal_map.get("tier", "A")).upper())
    tier_b = tier in {"B", "TIERB"}
    rejected_votes: list[dict[str, Any]] = []

    t0 = time.perf_counter()
    approved = False
    outcome_label = OutcomeLabel.UNSOUND.value
    quorum_result_dict: dict[str, Any]
    qp_effective = False

    if not isinstance(proposal, Mapping):
        quorum_result_dict = _quorum_result_to_dict(
            None,
            proposal_id=proposal_id,
            rejected_votes=[],
            extra_reason=f"invalid_proposal_type:{type(proposal).__name__}",
        )
    elif not proposal_map or not work_allowed(root, proposal_map):
        outcome_label = OutcomeLabel.UNOBSERVED.value
        quorum_result_dict = _quorum_result_to_dict(
            None, proposal_id=proposal_id, rejected_votes=[], extra_reason="no_actionable_proposal"
        )
    elif not isinstance(votes, Sequence) or isinstance(votes, (str, bytes, bytearray)):
        quorum_result_dict = _quorum_result_to_dict(
            None,
            proposal_id=proposal_id,
            rejected_votes=[],
            extra_reason=f"invalid_votes_type:{type(votes).__name__}",
        )
    else:
        min_voters = proposal_map.get("min_voters", 2)
        require_diverse_models = proposal_map.get("require_diverse_models", True)
        quorum_ratio = proposal_map.get("quorum_ratio", 0.5)
        raw_approve = proposal_map.get("approve_choices")
        if isinstance(raw_approve, (list, tuple, set, frozenset)) and raw_approve:
            approve_choices = frozenset(str(c).strip().upper() for c in raw_approve if str(c).strip())
        else:
            approve_choices = _DEFAULT_APPROVE_CHOICES

        ballot: QuorumBallot | None = None
        try:
            if not tier_b and tier not in {"A", "TIERA"}:
                raise ValueError("unknown authorization tier")
            if not isinstance(proposer_id, str) or (tier_b and not proposer_id.strip()):
                raise ValueError("invalid or missing proposer_id")
            if tier_b and (
                min_voters < 2
                or require_diverse_models is not True
                or quorum_ratio < 0.5
                or proposal_map.get("require_human_approval", True) is not True
                or raw_approve is not None
            ):
                raise ValueError("Tier B authorization policy cannot be weakened")
            ballot = QuorumBallot(
                min_voters=min_voters,
                require_diverse_models=require_diverse_models,
                quorum_ratio=quorum_ratio,
            )
        except (TypeError, ValueError) as exc:
            quorum_result_dict = _quorum_result_to_dict(
                None,
                proposal_id=proposal_id,
                rejected_votes=[],
                extra_reason=f"invalid_quorum_policy:{exc}",
            )

        if ballot is not None:
            for idx, raw_vote in enumerate(votes):
                if not isinstance(raw_vote, Mapping):
                    rejected_votes.append(
                        {"index": idx, "reason": f"vote_not_mapping:{type(raw_vote).__name__}"}
                    )
                    continue
                voter_id = raw_vote.get("voter_id")
                model_family = raw_vote.get("model_family")
                choice = raw_vote.get("choice")
                rationale = raw_vote.get("rationale", "")
                if not all(isinstance(v, str) for v in (voter_id, model_family, choice, rationale)):
                    rejected_votes.append(
                        {"index": idx, "voter_id": str(voter_id), "reason": "non_string_vote_field"}
                    )
                    continue
                try:
                    if proposer_id and voter_id.strip().casefold() == proposer_id.strip().casefold():
                        raise ValueError("proposer cannot vote on own proposal")
                    ballot.record_vote(
                        Vote(
                            voter_id=voter_id.casefold(),
                            model_family=model_family,
                            choice=choice,
                            rationale=rationale,
                        )
                    )
                except (TypeError, ValueError, RuntimeError) as exc:
                    rejected_votes.append(
                        {"index": idx, "voter_id": voter_id, "reason": str(exc)}
                    )

            if rejected_votes:
                # Fail-closed on malformed or duplicate votes (Byzantine integrity violation).
                approved = False
                outcome_label = OutcomeLabel.UNSOUND.value
                qp_effective = False
                quorum_result_dict = _quorum_result_to_dict(
                    None,
                    proposal_id=proposal_id,
                    rejected_votes=rejected_votes,
                    extra_reason=f"byzantine_or_malformed_votes:{len(rejected_votes)}",
                )
            else:
                qr = ballot.tally()
                if qr.outcome == BallotOutcome.CONSENSUS:
                    winner_norm = str(qr.winner or "").strip().upper()
                    approved = winner_norm in approve_choices
                    qp_effective = True
                    outcome_label = OutcomeLabel.SOUND.value
                else:
                    approved = False
                    outcome_label = OutcomeLabel.UNOBSERVED.value
                quorum_result_dict = _quorum_result_to_dict(
                    qr,
                    proposal_id=proposal_id,
                    rejected_votes=[],
                )
                if tier_b and approved:
                    # A caller-provided ballot cannot attest to an independent
                    # human action. Preserve the tally for the human handoff.
                    approved = False
                    qp_effective = False
                    outcome_label = OutcomeLabel.UNOBSERVED.value
                    quorum_result_dict.update(
                        outcome=BallotOutcome.ESCALATE.value,
                        winner=None,
                        reason="independent_human_approval_required",
                    )

    qp_latency_ms = (time.perf_counter() - t0) * 1000.0
    ledger_events.append(
        _emit_organ(
            root,
            run_execution_id,
            "quorum_policy",
            effective=qp_effective,
            outcome_label=outcome_label,
            latency_ms=qp_latency_ms,
            detail={
                "proposal_id": proposal_id,
                "approved": approved,
                "outcome": quorum_result_dict["outcome"],
                "rejected_count": len(rejected_votes),
            },
        )
    )

    t0 = time.perf_counter()
    normalized_label = normalize_outcome_label(outcome_label).value
    ol_latency_ms = (time.perf_counter() - t0) * 1000.0
    ledger_events.append(
        _emit_organ(
            root,
            run_execution_id,
            "outcome_labels",
            effective=qp_effective,
            outcome_label=normalized_label,
            latency_ms=ol_latency_ms,
            detail={
                "proposal_id": proposal_id,
                "outcome_label": normalized_label,
            },
        )
    )

    ok = normalized_label != OutcomeLabel.UNSOUND.value
    _emit_mesh_decision_effect(
        "fractalpus.octopus_mesh.neural_routing",
        consumer_id="bus_pre_dispatch.neural_routing_consumer",
        activation_mechanism="bus_pre_dispatch:octopus_mesh.neural_routing.route_task_neural",
        before=f"proposal:{proposal_id}:pending",
        after=f"outcome:{quorum_result_dict['outcome']}:approved:{approved}:label:{normalized_label}",
        receipt_id=run_execution_id,
        phase="bus_pre_dispatch",
        effective=bool(qp_effective),
        provenance="dry_run" if proposal_map.get("dry_run") else "live_execution",
        latency_ms=round(max(0.0, qp_latency_ms + ol_latency_ms), 4),
        repo_root=root,
        execution_id=f"{run_execution_id}:quorum_decision",
        detail={
            "proposal_id": proposal_id,
            "approved": bool(approved),
            "outcome": quorum_result_dict["outcome"],
            "outcome_label": normalized_label,
            "rejected_count": len(rejected_votes),
        },
    )
    return {
        "ok": ok,
        "execution_id": run_execution_id,
        "approved": approved,
        "quorum_result": quorum_result_dict,
        "outcome_label": normalized_label,
        "ledger_events": ledger_events,
    }
