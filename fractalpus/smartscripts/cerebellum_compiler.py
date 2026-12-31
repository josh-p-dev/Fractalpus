"""Procedural Cerebellum Auto-Compiler facade.

Thin backward-compatible facade delegating all implementation to the modular
cell package ``fractalpus.smartscripts.cerebellum_cells.compiler``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    BudgetLedger,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.smartscripts._primitives import (
    CompilationGateError,
    InputParamSpec,
    SkillCondition,
    _canonical_json,
    _sha256_hex,
    _slugify,
    _utc_now_iso,
)
from fractalpus.smartscripts.cerebellum_cells.compiler import (
    CEREBELLUM_BUNDLE_FORMAT,
    CEREBELLUM_DAG_SCHEMA_VERSION,
    DEFAULT_CEREBELLUM_STORE_DIR,
    DEFAULT_DEMOTION_RULES,
    TIER_LOCAL_CODE,
    TIER_SYSTEM1_JEV,
    TIER_SYSTEM2_ESCALATE,
    ActionSpaceDemotionCompiler,
    CerebellumAutoCompiler,
    CerebellumCompileReport,
    CerebellumDagRunner,
    CerebellumReplayReceipt,
    CompiledCerebellumDag,
    DemotionEquivalenceReceipt,
    DemotionEquivalenceVerifier,
    DemotionMatch,
    DemotionReport,
    DemotionRule,
    FactoredSubPlaybook,
    OutcomeLabel,
    assert_trajectory_compilation_safe,
    check_tier_b_compilation_safety,
    compile_from_ghost_traces,
    demote_gui_trajectory,
    factor_repeated_motifs,
    ingest_cognitive_traces,
    ingest_ghost_trace_v2,
    ingest_multi_source_traces,
    load_outcome_labels,
    replay_compiled_cerebellum,
    verify_demotion_equivalence,
)
from fractalpus.smartscripts.cerebellum_cells.compiler.constants import (
    EXECUTION_KIND_LOCAL,
    _SSOT_REFS,
)
from fractalpus.smartscripts.cerebellum_cells.compiler.dag_runner import (
    _extract_heal_strategy_and_confidence,
)
from fractalpus.smartscripts.cerebellum_cells.compiler.demotion_verifier import (
    _safe_run_argv,
)
from fractalpus.smartscripts.cerebellum_cells.compiler.io_templates import (
    _atomic_write_json,
    _read_json_or_jsonl,
)
from fractalpus.smartscripts.cerebellum_cells.compiler.safety_motifs import (
    _step_text_blob,
)
from fractalpus.smartscripts.dag import (
    PLAN_SCHEMA_VERSION,
    DagNode,
    DagPlan,
    canonical_json_dumps,
    compile_dag,
    lift_plan,
    resolve_adaptive_concurrency,
    resolve_escalate_s2_route,
)
from fractalpus.smartscripts.dag_executor import (
    HybridDagExecutor,
    NodeExecutionReceipt,
    SmartScriptDagReceipt,
    compute_execution_waves,
)
from fractalpus.smartscripts.jev_s1_adapter import (
    ConformalGate,
    JevS1Decision,
    ask_s1_pack,
    decide_tri_state,
    propose_drift_heal,
)
from fractalpus.smartscripts.recorder import detect_hollowing_shortcut
from fractalpus.smartscripts.subplaybook import (
    SubPlaybookCache,
    SubPlaybookComposer,
    SubPlaybookContract,
    SubPlaybookCycleError,
    SubPlaybookReceipt,
    detect_call_graph_cycles,
    parse_immutable_ref,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    DEFAULT_SLA_MS,
    LOCAL_ANCHOR_RING_RESOLVER_KIND,
    ActionTrajectory,
    BrowserAnchor,
    CerebellumError,
    CliAnchor,
    CompiledPlaybook,
    DesktopAnchor,
    DriftResolution,
    DriftSignal,
    GroundingCascadeDriftResolver,
    HostedJevVisionDriftResolver,
    HybridNodeAnchor,
    PlaybookIntegrityError,
    SubPlaybookAnchor,
    TierBCompilationBlockedError,
    TrajectoryCluster,
    TrajectoryStep,
    _analyze_cluster_parametrization,
    _evaluate_step_postconditions,
    cluster_trajectories,
    compute_trajectory_fingerprint,
    detect_step_drift,
    is_tier_b_blocked_step,
    normalize_trajectory,
    populate_desktop_anchor_ring,
    resolve_local_anchor_ring_drift,
)

def validate_compiler_thresholds(
    *,
    min_support: int = 2,
    min_motif_len: int = 2,
    min_motif_occurrences: int = 2,
    timeout_sec: float | None = None,
    threshold: float | None = None,
) -> dict[str, int | float]:
    """Fail-closed validation for cerebellum compiler numeric thresholds."""
    checked: dict[str, int | float] = {}
    for name, val in (
        ("min_support", min_support),
        ("min_motif_len", min_motif_len),
        ("min_motif_occurrences", min_motif_occurrences),
    ):
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            raise CerebellumError(
                f"{name} must be an exact non-bool int >= 1, got {val!r}"
            )
        checked[name] = val
    if timeout_sec is not None:
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
            raise CerebellumError(
                f"timeout_sec must be a finite positive number, got {timeout_sec!r}"
            )
        t_val = float(timeout_sec)
        if not math.isfinite(t_val) or t_val <= 0.0:
            raise CerebellumError(
                f"timeout_sec must be finite and > 0, got {timeout_sec!r}"
            )
        checked["timeout_sec"] = t_val
    if threshold is not None:
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise CerebellumError(
                f"threshold must be a finite number in [0.0, 1.0], got {threshold!r}"
            )
        th_val = float(threshold)
        if not math.isfinite(th_val) or th_val < 0.0 or th_val > 1.0:
            raise CerebellumError(
                f"threshold must be finite and in [0.0, 1.0], got {threshold!r}"
            )
        checked["threshold"] = th_val
    return checked


def canonical_compilation_digest(payload: Any) -> str:
    """Return a deterministic SHA-256 hex digest, rejecting NaN/Inf values."""
    try:
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise CerebellumError(
            f"compilation payload is not strictly JSON-serializable: {exc}"
        ) from exc
    return hashlib.sha256(encoded).hexdigest()


def validate_compiled_dag_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Fail-closed validation for compiled cerebellum DAG payloads."""
    if not isinstance(payload, Mapping) or not payload:
        raise CerebellumError("compiled DAG payload must be a non-empty mapping")
    dag_id = payload.get("dag_id")
    if not isinstance(dag_id, str) or not dag_id.strip():
        raise CerebellumError(f"dag_id must be a non-empty string, got {dag_id!r}")
    nodes = payload.get("nodes")
    if not isinstance(nodes, (list, tuple)) or not nodes:
        raise CerebellumError("compiled DAG payload must include a non-empty 'nodes' sequence")
    seen_node_ids: set[str] = set()
    for idx, node in enumerate(nodes):
        if not isinstance(node, Mapping) or not node:
            raise CerebellumError(
                f"compiled DAG node at index {idx} must be a non-empty mapping"
            )
        raw_id = node.get("node_id") or node.get("id")
        if raw_id is not None:
            node_id = str(raw_id).strip()
            if not node_id:
                raise CerebellumError(
                    f"compiled DAG node at index {idx} has an empty node_id"
                )
            if node_id in seen_node_ids:
                raise CerebellumError(
                    f"duplicate node_id {node_id!r} in compiled DAG payload"
                )
            seen_node_ids.add(node_id)
        action = str(node.get("action") or "")
        params = node.get("params") if isinstance(node.get("params"), Mapping) else None
        hollow = detect_hollowing_shortcut(action, params)
        if hollow is not None:
            raise CerebellumError(
                f"Canon Law 1 violation: hollowing shortcut {hollow!r} rejected in "
                f"compiled DAG node at index {idx}"
            )
    if "edges" in payload and not isinstance(payload["edges"], (list, tuple)):
        raise CerebellumError("compiled DAG 'edges' must be a sequence when provided")
    # Ensure strict determinism and reject NaN/Inf anywhere in the payload.
    canonical_compilation_digest(payload)
    return dict(payload)


def compute_replay_metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return deterministic replay metadata for a validated compiled DAG payload."""
    validated = validate_compiled_dag_payload(payload)
    node_order: list[str] = []
    for idx, node in enumerate(validated["nodes"]):
        raw_id = node.get("node_id") or node.get("id")
        node_order.append(str(raw_id).strip() if raw_id is not None else f"node-{idx}")
    return {
        "dag_id": str(validated["dag_id"]).strip(),
        "schema_version": str(
            validated.get("schema_version") or CEREBELLUM_DAG_SCHEMA_VERSION
        ),
        "node_count": len(validated["nodes"]),
        "node_order": node_order,
        "digest": canonical_compilation_digest(validated),
    }


__all__ = [
    "CEREBELLUM_DAG_SCHEMA_VERSION",
    "CEREBELLUM_BUNDLE_FORMAT",
    "DEFAULT_CEREBELLUM_STORE_DIR",
    "TIER_LOCAL_CODE",
    "TIER_SYSTEM1_JEV",
    "TIER_SYSTEM2_ESCALATE",
    "CerebellumError",
    "TierBCompilationBlockedError",
    "PlaybookIntegrityError",
    "SubPlaybookCycleError",
    "OutcomeLabel",
    "FactoredSubPlaybook",
    "DemotionMatch",
    "DemotionRule",
    "DemotionReport",
    "DemotionEquivalenceReceipt",
    "DemotionEquivalenceVerifier",
    "verify_demotion_equivalence",
    "ActionSpaceDemotionCompiler",
    "DEFAULT_DEMOTION_RULES",
    "demote_gui_trajectory",
    "CompiledCerebellumDag",
    "CerebellumCompileReport",
    "CerebellumReplayReceipt",
    "load_outcome_labels",
    "ingest_ghost_trace_v2",
    "ingest_cognitive_traces",
    "ingest_multi_source_traces",
    "check_tier_b_compilation_safety",
    "assert_trajectory_compilation_safe",
    "factor_repeated_motifs",
    "CerebellumAutoCompiler",
    "CerebellumDagRunner",
    "GroundingCascadeDriftResolver",
    "compile_from_ghost_traces",
    "replay_compiled_cerebellum",
    "validate_compiler_thresholds",
    "canonical_compilation_digest",
    "validate_compiled_dag_payload",
    "compute_replay_metadata",
]
