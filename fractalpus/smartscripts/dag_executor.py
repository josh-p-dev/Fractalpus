"""Hybrid ``smartscript.v2`` DAG Executor (Strangler-Fig over ``smartscript-depot``).

Delegates core DAG topological validation/ordering, ``Pipe >>`` / ``FanOut |``
algebra, speculative ``Race``/``Speculate``, verdict folding, SmartScript factory
composition, and ASCII/Mermaid visualization to ``smartscript_depot`` when
installed, with a clean stdlib fallback for isolated wheel environments.

Fractalpus-specific domain adapters remain thin and local:
- Fail-closed G1–G6 circuit breakers and Tier-B action blocking
- OpenRouter ``:floor`` embedded S2 transport with secret redaction & budget accounting
- Hosted System-1 Jev calls (``ask_s1_pack``) & conformal tri-state gating
- Native portal S0 bridge, Sub-Playbook composer, & legacy SmartScriptRuntime helpers
- CLI self-probe: ``python -B -m fractalpus.smartscripts.dag_executor --verify-live``
"""

from __future__ import annotations

import argparse
import json
import logging
import tempfile
import time
import types
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from functools import partial
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    BudgetLedger,
)
from fractalpus.smartscripts._primitives import (
    TRACE_MAX_ABORTS,
    TraceAbortTracker,
    _utc_now_iso,
    classify_step_effect,
    compute_commit_point_index,
)
from fractalpus.smartscripts._primitives import (
    _evaluate_condition as _evaluate_skill_condition,
)
from fractalpus.smartscripts.breakers import (
    BreakerResult,
    check_g1_preflight,
    check_g2_retry_cause,
    check_g4_author_loop,
)
from fractalpus.smartscripts.dag import (
    DagNode,
    DagPlan,
    DagValidationError,
    lift_plan,
    reduce_g8_verdicts,
    resolve_adaptive_concurrency,
)
from fractalpus.smartscripts.jev_s1_adapter import (
    ConformalGate,
)
from fractalpus.smartscripts.native_executor_bridge import (
    NATIVE_BACKEND as _NATIVE_BLOOD_BACKEND,
)
from fractalpus.smartscripts.parallel_fanout_executor import (
    FanoutExecutionReceipt,
    HeadroomSample,
    compute_dynamic_fanout_width,
    execute_parallel_fanout_wave,
)
from fractalpus.smartscripts.s0_dag_bridge import (
    RUNTIME_ENGINE_FALLBACK,
    RUNTIME_ENGINE_NATIVE,
    S0DagExecutionReceipt,
    S0DagNode,
    S0DagNodeReceipt,
    S0DagValidationError,
    build_s0_workflow_from_plan,
    dispatch_s0_node,
    execute_plan_via_s0_bridge,
    execute_s0_dag,
    resolve_s0_runtime_binary,
    topological_sort_s0_dag,
    verify_s0_dag_parity,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    is_tier_b_blocked_step,
)
from fractalpus.smartscripts_cells.pipeline_graph_validator import (
    PipelineDiagnostic,
    PipelineGraphValidationError,
    PipelineStageSpec,
    PipelineValidationReport,
    simulate_pipeline_dry_run,
    validate_pipeline_graph,
)

# ---------------------------------------------------------------------------
# Guarded smartscript-depot imports (graceful fallback for isolated wheels)
# ---------------------------------------------------------------------------

try:
    import smartscript_depot as _depot_pkg
    from smartscript_depot.core.algebra import AlgebraicResult as _DepotAlgebraicResult
    from smartscript_depot.core.algebra import Branch as _DepotBranch
    from smartscript_depot.core.algebra import Comb as _DepotComb
    from smartscript_depot.core.algebra import ExecContext as _DepotExecContext
    from smartscript_depot.core.algebra import FanOut as _DepotFanOut
    from smartscript_depot.core.algebra import Invoke as _DepotInvoke
    from smartscript_depot.core.algebra import Map as _DepotMap
    from smartscript_depot.core.algebra import Pipe as _DepotPipe
    from smartscript_depot.core.base import SmartScript as _DepotSmartScript
    from smartscript_depot.core.dag import DagManifest as _DepotDagManifest
    from smartscript_depot.core.dag import DagNode as _DepotDagNode
    from smartscript_depot.core.dag import (
        DagValidationError as _DepotDagValidationError,
    )
    from smartscript_depot.core.dag import topological_sort_steps as _depot_topo_sort
    from smartscript_depot.core.executor import DagExecutor as _DepotDagExecutor
    from smartscript_depot.core.factory import (
        SmartScriptFactory as _DepotSmartScriptFactory,
    )
    from smartscript_depot.core.verdicts import (
        AlignmentVerdict as _DepotAlignmentVerdict,
    )
    from smartscript_depot.core.verdicts import (
        ConstitutionalVerdictV1 as _DepotConstitutionalVerdictV1,
    )
    from smartscript_depot.core.verdicts import (
        SmartScriptRunReceipt as _DepotRunReceipt,
    )
    from smartscript_depot.core.verdicts import (
        canonical_json_dumps as _depot_canonical_json_dumps,
    )

    HAS_SMARTSCRIPT_DEPOT: bool = True
    SMARTSCRIPT_DEPOT_VERSION: str | None = str(getattr(_depot_pkg, "__version__", "unknown"))
except ImportError:
    _depot_pkg = None  # type: ignore[assignment]
    _DepotAlgebraicResult = None  # type: ignore[assignment,misc]
    _DepotBranch = None  # type: ignore[assignment,misc]
    _DepotComb = None  # type: ignore[assignment,misc]
    _DepotExecContext = None  # type: ignore[assignment,misc]
    _DepotFanOut = None  # type: ignore[assignment,misc]
    _DepotInvoke = None  # type: ignore[assignment,misc]
    _DepotMap = None  # type: ignore[assignment,misc]
    _DepotPipe = None  # type: ignore[assignment,misc]
    _DepotSmartScript = None  # type: ignore[assignment,misc]
    _DepotDagManifest = None  # type: ignore[assignment,misc]
    _DepotDagNode = None  # type: ignore[assignment,misc]
    _DepotDagValidationError = ValueError  # type: ignore[assignment,misc]
    _depot_topo_sort = None  # type: ignore[assignment]
    _DepotDagExecutor = None  # type: ignore[assignment,misc]
    _DepotSmartScriptFactory = None  # type: ignore[assignment,misc]
    _DepotAlignmentVerdict = None  # type: ignore[assignment,misc]
    _DepotConstitutionalVerdictV1 = None  # type: ignore[assignment,misc]
    _DepotRunReceipt = None  # type: ignore[assignment,misc]
    _depot_canonical_json_dumps = None  # type: ignore[assignment]

    HAS_SMARTSCRIPT_DEPOT = False
    SMARTSCRIPT_DEPOT_VERSION = None

# Optional / pruned v0.3.x namespaces (tracked separately so missing frontier/
# visualize/ledger modules never disable core smartscript_depot 0.7.0+).
try:
    from smartscript_depot.frontier.speculative import ArmOutcome as _DepotArmOutcome
    from smartscript_depot.frontier.speculative import Race as _DepotRace
    from smartscript_depot.frontier.speculative import Speculate as _DepotSpeculate
    from smartscript_depot.frontier.speculative import (
        TournamentReceiptV1 as _DepotTournamentReceipt,
    )
    from smartscript_depot.frontier.speculative import (
        verdict_rank as _depot_verdict_rank,
    )

    HAS_SMARTSCRIPT_DEPOT_FRONTIER: bool = True
except ImportError:
    _DepotArmOutcome = None  # type: ignore[assignment,misc]
    _DepotRace = None  # type: ignore[assignment,misc]
    _DepotSpeculate = None  # type: ignore[assignment,misc]
    _DepotTournamentReceipt = None  # type: ignore[assignment,misc]
    _depot_verdict_rank = None  # type: ignore[assignment]

    HAS_SMARTSCRIPT_DEPOT_FRONTIER = False

try:
    from smartscript_depot.frontier.visualize import (
        render_ascii_tree as _depot_render_ascii_tree,
    )
    from smartscript_depot.frontier.visualize import (
        render_mermaid as _depot_render_mermaid,
    )

    HAS_SMARTSCRIPT_DEPOT_VISUALIZE: bool = True
except ImportError:
    _depot_render_ascii_tree = None  # type: ignore[assignment]
    _depot_render_mermaid = None  # type: ignore[assignment]

    HAS_SMARTSCRIPT_DEPOT_VISUALIZE = False

try:
    import smartscript_depot.ledger as _depot_ledger_mod  # type: ignore[import-not-found]

    HAS_SMARTSCRIPT_DEPOT_LEDGER: bool = _depot_ledger_mod is not None
except ImportError:
    _depot_ledger_mod = None
    HAS_SMARTSCRIPT_DEPOT_LEDGER = False

_ACTIVE_BACKEND: str = "smartscript_depot" if HAS_SMARTSCRIPT_DEPOT else "fallback"

logger = logging.getLogger("fractalpus.smartscripts.runtime")

__all__ = [
    "EMBEDDED_S2_INPUT_USD_PER_1M",
    "EMBEDDED_S2_OUTPUT_USD_PER_1M",
    "HAS_SMARTSCRIPT_DEPOT",
    "HAS_SMARTSCRIPT_DEPOT_FRONTIER",
    "HAS_SMARTSCRIPT_DEPOT_LEDGER",
    "HAS_SMARTSCRIPT_DEPOT_VISUALIZE",
    "OPENROUTER_CHAT_COMPLETIONS_URL",
    "RUNTIME_ENGINE_FALLBACK",
    "RUNTIME_ENGINE_NATIVE",
    "SMARTSCRIPT_DEPOT_VERSION",
    "BreakerTrippedError",
    "DagExecutionError",
    "FanoutExecutionReceipt",
    "HeadroomSample",
    "HybridDagExecutor",
    "NodeExecutionReceipt",
    "PipelineDiagnostic",
    "PipelineGraphValidationError",
    "PipelineStageSpec",
    "PipelineValidationReport",
    "S0DagExecutionReceipt",
    "S0DagNode",
    "S0DagNodeReceipt",
    "S0DagValidationError",
    "SmartScriptDagReceipt",
    "SubPlaybookCache",
    "SubPlaybookComposer",
    "SubPlaybookContract",
    "SubPlaybookContractError",
    "SubPlaybookCycleError",
    "SubPlaybookDepthError",
    "SubPlaybookError",
    "SubPlaybookReceipt",
    "TierBBlockedError",
    "apply_output_namespace",
    "bind_parameters",
    "build_s0_workflow_from_plan",
    "compose_dag_smartscript",
    "compute_acyclic_depth",
    "compute_dynamic_fanout_width",
    "compute_execution_waves",
    "detect_call_graph_cycles",
    "dispatch_s0_node",
    "estimate_embedded_s2_cost_usd",
    "execute_dag_wave_with_backpressure",
    "execute_depot_manifest",
    "execute_parallel_fanout_wave",
    "execute_plan_via_s0_bridge",
    "execute_s0_dag",
    "execute_step",
    "execute_step_once",
    "get_skill_status",
    "get_stats",
    "main",
    "parse_immutable_ref",
    "render_dag_ascii",
    "render_dag_mermaid",
    "render_step_params",
    "resolve_s0_runtime_binary",
    "retire_skill",
    "run_canary_recovery",
    "run_skill",
    "run_speculative_pair",
    "run_speculative_race",
    "shadow_verify_skill",
    "simulate_pipeline_dry_run",
    "topological_sort_s0_dag",
    "update_capability_index",
    "validate_and_simulate_pipeline",
    "validate_contract_values",
    "validate_inputs",
    "validate_pipeline_graph",
    "verify_deterministic_replay",
    "verify_s0_dag_parity",
]

from fractalpus.smartscripts.dag_cells.dag_graph_planner import (
    SubPlaybookCache,
    SubPlaybookComposer,
    SubPlaybookContract,
    SubPlaybookContractError,
    SubPlaybookCycleError,
    SubPlaybookDepthError,
    SubPlaybookError,
    SubPlaybookReceipt,
    _bind_value,  # noqa: F401
    _plan_to_depot_manifest,  # noqa: F401
    _RegisteredEntry,  # noqa: F401
    _validate_dag_plan_nodes,
    _validate_finite_non_negative_number,  # noqa: F401
    _validate_non_negative_int,  # noqa: F401
    _validate_typed_specs,  # noqa: F401
    apply_output_namespace,
    bind_parameters,
    compute_acyclic_depth,
    compute_execution_waves,
    parse_immutable_ref,
    render_dag_ascii,
    render_dag_mermaid,
    validate_and_simulate_pipeline,
    validate_contract_values,
)
from fractalpus.smartscripts.dag_cells.dag_node_runner import (
    OPENROUTER_CHAT_COMPLETIONS_URL,
    _build_step_proxy,
    _extract_hybrid_anchor,
    _invoke_openrouter_embedded_s2,  # noqa: F401
    compose_dag_smartscript,
    execute_dag_wave_with_backpressure,
    execute_depot_manifest,
    run_speculative_pair,
    run_speculative_race,
)
from fractalpus.smartscripts.dag_cells.dag_node_runner import (
    run_agentic_explore_node as _run_agentic_explore_node_impl,
)
from fractalpus.smartscripts.dag_cells.dag_node_runner import (
    run_call_node as _run_call_node_impl,
)
from fractalpus.smartscripts.dag_cells.dag_node_runner import (
    run_det_node as _run_det_node_impl,
)
from fractalpus.smartscripts.dag_cells.dag_node_runner import (
    run_embedded_s2_node as _run_embedded_s2_node_impl,
)
from fractalpus.smartscripts.dag_cells.dag_node_runner import (
    run_escalate_s2_node as _run_escalate_s2_node_impl,
)
from fractalpus.smartscripts.dag_cells.dag_node_runner import (
    run_ghost_hands_act_node as _run_ghost_hands_act_node_impl,
)
from fractalpus.smartscripts.dag_cells.dag_node_runner import (
    run_jev_s1_node as _run_jev_s1_node_impl,
)
from fractalpus.smartscripts.dag_cells.dag_node_runner import (
    run_multimodal_s2_node as _run_multimodal_s2_node_impl,
)
from fractalpus.smartscripts.dag_cells.dag_receipt_builder import (
    BreakerTrippedError,
    DagExecutionError,
    NodeExecutionReceipt,
    SmartScriptDagReceipt,
    TierBBlockedError,
    _emit_cerebellum_trajectory,  # noqa: F401
    _fold_depot_verdict,  # noqa: F401
    _mk_receipt,
    _record_dag_cerebellum_trajectory,  # noqa: F401
    _record_live_cerebellum_trajectory,
    _validate_node_output,
)
from fractalpus.smartscripts.dag_cells.dag_receipt_builder import (
    compute_frontier_causal_blame as _compute_frontier_causal_blame_impl,
)
from fractalpus.smartscripts.dag_cells.dag_receipt_builder import (
    finalize_dag_receipt as _finalize_dag_receipt_impl,
)
from fractalpus.smartscripts.dag_cells.dag_receipt_builder import (
    plan_to_frontier_manifest as _plan_to_frontier_manifest_impl,
)
from fractalpus.smartscripts.dag_cells.dag_receipt_builder import (
    record_frontier_merkle_ledger as _record_frontier_merkle_ledger_impl,
)
from fractalpus.smartscripts.dag_cells.dag_receipt_builder import (
    resolve_merkle_ledger_db_path as _resolve_merkle_ledger_db_path_impl,
)
from fractalpus.smartscripts.dag_cells.dag_receipt_builder import (
    resolve_private_cerebellum_dir as _resolve_private_cerebellum_dir_impl,
)
from fractalpus.smartscripts.dag_cells.dag_receipt_builder import (
    run_frontier_pre_execution_gate as _run_frontier_pre_execution_gate_impl,
)
from fractalpus.smartscripts.dag_cells.dag_receipt_builder import (
    run_preflight_breakers as _run_preflight_breakers_impl,
)
from fractalpus.smartscripts_cells.dag_and_fleet_helpers import (
    _EMBEDDED_S2_SECRET_PATTERNS,  # noqa: F401
    _MISSING,  # noqa: F401
    EMBEDDED_S2_INPUT_USD_PER_1M,
    EMBEDDED_S2_OUTPUT_USD_PER_1M,
    _emit_smartscript_live_receipt,
    _evaluate_condition,
    _extract_g8_verdicts,
    _extract_portal_verb_params,  # noqa: F401
    _invoke_callable,
    _invoke_portal_verb_handler,  # noqa: F401
    _load_openrouter_api_key,  # noqa: F401
    _normalize_sha256,  # noqa: F401
    _redact_embedded_s2_text,  # noqa: F401
    _resolve_dotted_path,  # noqa: F401
    _runner_accepts_child_invoker,  # noqa: F401
    detect_call_graph_cycles,
    estimate_embedded_s2_cost_usd,
)

# ---------------------------------------------------------------------------
# HybridDagExecutor (delegating algebra, waves, speculative, verdicts)
# ---------------------------------------------------------------------------


class HybridDagExecutor:
    """Executes ``smartscript.v2`` Hybrid DAG plans with fail-closed breakers and receipts."""

    def __init__(
        self,
        *,
        callables: Mapping[str, Callable[..., Any]] | None = None,
        subplaybook_executor: Callable[..., Any] | None = None,
        subplaybook_composer: Any | None = None,
        s2_handler: Callable[..., Any] | None = None,
        motor_handler: Callable[..., Any] | None = None,
        embedded_s2_fn: Callable[..., dict[str, Any]] | None = None,
        agentic_engine: Any | None = None,
        openrouter_base_url: str | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
        budget_ledger: BudgetLedger | None = None,
        conformal_gate: ConformalGate | None = None,
        requested_concurrency: int | None = None,
        receipt_path: str | Path | None = None,
        raise_on_block: bool = False,
        worktree_path: str | Path | None = None,
        required_paths: Sequence[str | Path] = (),
        required_commands: Sequence[str] = ("git",),
        require_python: bool = True,
        min_free_bytes: int | None = None,
        tracker: TraceAbortTracker | None = None,
        cause_counts: Mapping[str, int] | None = None,
        max_aborts: int = TRACE_MAX_ABORTS,
        max_same_cause: int | None = None,
        contract_payload: Mapping[str, Any] | None = None,
        contract_required_keys: Sequence[str] = (),
        contract_timestamp_iso: str | None = None,
        contract_max_age_s: float | None = None,
        cli_path: str | Path | None = None,
        expected_subcommands: Sequence[str] | None = None,
        lock_path: str | Path | None = None,
        lock_pid: int | None = None,
        forbidden_paths: Sequence[str | Path] = (),
        repo_root: str | Path | None = None,
        base_ref: str | None = None,
        head_ref: str | None = None,
        raw_payload: str | bytes | Mapping[str, Any] | None = None,
        payload_required_keys: Sequence[str] = (),
        payload_max_bytes: int | None = None,
        outage_tracker: TraceAbortTracker | None = None,
        branch_name: str | None = None,
        disallowed_branches: Sequence[str] = ("main", "master"),
        conflict_probe: Mapping[str, Any] | None = None,
        gate_exit_codes: Mapping[str, int] | None = None,
        budget_scope: str = "daily_jev",
        cerebellum_dir: str | Path | None = None,
        dry_run: bool = False,
        record_trajectories: bool = True,
        enable_frontier_verification: bool = True,
        enforce_ifc: bool = False,
        frontier_cost_profile: str = "balanced",
        frontier_policy: Mapping[str, Any] | None = None,
        ops_dir: str | Path | None = None,
        merkle_ledger_path: str | Path | None = None,
        enable_causal_blame: bool = True,
        prefer_native: bool = True,
        native_bin: str | Path | None = None,
    ) -> None:
        self.callables = dict(callables or {})
        self.subplaybook_executor = subplaybook_executor
        self.subplaybook_composer = subplaybook_composer
        self.s2_handler = s2_handler
        self.motor_handler = motor_handler
        self.embedded_s2_fn = embedded_s2_fn
        self.agentic_engine = agentic_engine
        self.openrouter_base_url = openrouter_base_url
        self.ask_pack_fn = ask_pack_fn
        self.budget_ledger = budget_ledger
        self.conformal_gate = conformal_gate
        self.requested_concurrency = requested_concurrency
        self.receipt_path = Path(receipt_path) if receipt_path is not None else None
        self.raise_on_block = bool(raise_on_block)
        self.worktree_path = worktree_path
        self.required_paths = tuple(required_paths)
        self.required_commands = tuple(required_commands)
        self.require_python = bool(require_python)
        self.min_free_bytes = min_free_bytes
        self.tracker = tracker
        self.cause_counts = cause_counts
        self.max_aborts = int(max_aborts)
        self.max_same_cause = max_same_cause
        self.contract_payload = contract_payload
        self.contract_required_keys = tuple(contract_required_keys)
        self.contract_timestamp_iso = contract_timestamp_iso
        self.contract_max_age_s = contract_max_age_s
        self.cli_path = cli_path
        self.expected_subcommands = expected_subcommands
        self.lock_path = lock_path
        self.lock_pid = lock_pid
        self.forbidden_paths = tuple(forbidden_paths)
        self.repo_root = repo_root
        self.base_ref = base_ref
        self.head_ref = head_ref
        self.raw_payload = raw_payload
        self.payload_required_keys = tuple(payload_required_keys)
        self.payload_max_bytes = payload_max_bytes
        self.outage_tracker = outage_tracker
        self.branch_name = branch_name
        self.disallowed_branches = tuple(disallowed_branches)
        self.conflict_probe = conflict_probe
        self.gate_exit_codes = gate_exit_codes
        self.budget_scope = budget_scope
        self.cerebellum_dir = Path(cerebellum_dir) if cerebellum_dir is not None else None
        self.dry_run = bool(dry_run)
        self.record_trajectories = bool(record_trajectories)
        self.enable_frontier_verification = bool(enable_frontier_verification)
        self.enforce_ifc = bool(enforce_ifc)
        self.frontier_cost_profile = str(frontier_cost_profile)
        self.frontier_policy = dict(frontier_policy) if frontier_policy is not None else None
        self.ops_dir = Path(ops_dir) if ops_dir is not None else None
        self.merkle_ledger_path = Path(merkle_ledger_path) if merkle_ledger_path is not None else None
        self.enable_causal_blame = bool(enable_causal_blame)
        self.prefer_native = bool(prefer_native)
        self.native_bin = native_bin

    def _get_effective_s2_handler(self) -> Callable[..., Any] | None:
        if self.s2_handler is not None:
            return self.s2_handler
        try:
            from fractalpus.smartscripts.s2_providers import build_default_s2_handler

            return build_default_s2_handler(repo_root=self.repo_root)
        except Exception:  # noqa: BLE001
            return None

    def _plan_to_frontier_manifest(self, plan: DagPlan) -> dict[str, Any]:
        return _plan_to_frontier_manifest_impl(plan)

    def _run_frontier_pre_execution_gate(self, plan: DagPlan) -> dict[str, Any] | None:
        return _run_frontier_pre_execution_gate_impl(self, plan)

    def _resolve_merkle_ledger_db_path(self) -> Path | None:
        return _resolve_merkle_ledger_db_path_impl(self)

    def _record_frontier_merkle_ledger(
        self,
        *,
        plan: DagPlan,
        node_receipts: list[NodeExecutionReceipt],
        run_id: str,
        status: str,
    ) -> dict[str, Any] | None:
        return _record_frontier_merkle_ledger_impl(
            self,
            plan=plan,
            node_receipts=node_receipts,
            run_id=run_id,
            status=status,
        )

    def _compute_frontier_causal_blame(
        self,
        *,
        plan: DagPlan,
        node_receipts: list[NodeExecutionReceipt],
        run_id: str,
    ) -> dict[str, Any] | None:
        return _compute_frontier_causal_blame_impl(
            self,
            plan=plan,
            node_receipts=node_receipts,
            run_id=run_id,
        )

    def _run_preflight_breakers(self) -> list[BreakerResult]:
        return _run_preflight_breakers_impl(self)

    def _resolve_private_cerebellum_dir(self) -> Path | None:
        return _resolve_private_cerebellum_dir_impl(self)

    def _finalize_receipt(
        self,
        *,
        plan: DagPlan,
        status: str,
        started_at_utc: str,
        t0: float,
        adaptive_concurrency: dict[str, Any],
        wave_count: int,
        node_receipts: list[NodeExecutionReceipt],
        breaker_results: list[dict[str, Any]],
        g8_verdict: dict[str, Any] | None = None,
        error: str | None = None,
        native_blood: bool = False,
        native_fallback_reason: str | None = None,
        frontier_verification: dict[str, Any] | None = None,
        merkle_ledger: dict[str, Any] | None = None,
        causal_blame: dict[str, Any] | None = None,
    ) -> SmartScriptDagReceipt:
        return _finalize_dag_receipt_impl(
            self,
            plan=plan,
            status=status,
            started_at_utc=started_at_utc,
            t0=t0,
            adaptive_concurrency=adaptive_concurrency,
            wave_count=wave_count,
            node_receipts=node_receipts,
            breaker_results=breaker_results,
            g8_verdict=g8_verdict,
            error=error,
            native_blood=native_blood,
            native_fallback_reason=native_fallback_reason,
            frontier_verification=frontier_verification,
            merkle_ledger=merkle_ledger,
            causal_blame=causal_blame,
        )

    def _resolve_portal_verb_handler(self, verb_id: str) -> Callable[..., Any] | None:
        if verb_id in self.callables and callable(self.callables[verb_id]):
            return self.callables[verb_id]
        return None

    def _plan_is_native_compatible(self, plan: DagPlan) -> bool:
        if not plan.nodes:
            return False
        native_kinds = {"det", "pure_transform", "transform", "command", "native_command"}
        for node in plan.nodes:
            if node.kind not in native_kinds:
                return False
            spec = node.spec
            if spec.get("callable") is not None or spec.get("portal_verb") is not None:
                return False
            target_id = spec.get("target_id")
            if isinstance(target_id, str) and target_id.strip() in self.callables:
                return False
            hybrid_anchor = _extract_hybrid_anchor(node)
            blocked, _ = is_tier_b_blocked_step(_build_step_proxy(node, hybrid_anchor))
            if blocked:
                return False
        return True

    def try_native_blood_fast_path(
        self,
        plan: DagPlan,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Attempt default-ON native ``.blood`` DAG execution; return bridge result or ``None``."""
        if not self.prefer_native or not self._plan_is_native_compatible(plan):
            return None
        return execute_plan_via_s0_bridge(
            plan,
            context=context,
            callables=self.callables,
            dry_run=self.dry_run,
            prefer_native=True,
            native_bin=self.native_bin,
        )

    def execute(
        self,
        plan: DagPlan | Mapping[str, Any],
        *,
        context: Mapping[str, Any] | None = None,
    ) -> SmartScriptDagReceipt:
        t0 = time.perf_counter()
        started_at_utc = _utc_now_iso()
        if not isinstance(plan, (DagPlan, Mapping)):
            raise DagValidationError(f"DAG plan must be a DagPlan or mapping, got {type(plan).__name__}")
        dag_plan = lift_plan(plan) if isinstance(plan, Mapping) else plan
        _validate_dag_plan_nodes(dag_plan)
        ctx: dict[str, Any] = dict(context or {})

        adaptive_concurrency = resolve_adaptive_concurrency(requested=self.requested_concurrency)
        effective_workers = max(1, int(adaptive_concurrency.get("effective_concurrency", 1)))

        preflight_results = self._run_preflight_breakers()
        all_breaker_dicts = [r.to_dict() for r in preflight_results]
        for br in preflight_results:
            if br.status == "TRIP":
                if self.raise_on_block:
                    raise BreakerTrippedError(f"Preflight breaker {br.breaker} tripped: {br.reason}", breaker_result=br)
                return self._finalize_receipt(
                    plan=dag_plan, status="blocked", started_at_utc=started_at_utc, t0=t0,
                    adaptive_concurrency=adaptive_concurrency, wave_count=0, node_receipts=[],
                    breaker_results=all_breaker_dicts, error=br.reason,
                )

        frontier_verification = self._run_frontier_pre_execution_gate(dag_plan)
        if (
            self.enforce_ifc
            and isinstance(frontier_verification, Mapping)
            and frontier_verification.get("available") is True
            and frontier_verification.get("ok") is False
        ):
            ifc_err = str(
                frontier_verification.get("error")
                or "Static CaMeL IFC policy rejected DAG execution"
            )
            if self.raise_on_block:
                raise DagExecutionError(f"Static CaMeL IFC blocked plan {dag_plan.plan_id!r}: {ifc_err}")
            return self._finalize_receipt(
                plan=dag_plan,
                status="blocked",
                started_at_utc=started_at_utc,
                t0=t0,
                adaptive_concurrency=adaptive_concurrency,
                wave_count=0,
                node_receipts=[],
                breaker_results=all_breaker_dicts,
                error=ifc_err,
                frontier_verification=dict(frontier_verification),
            )

        native_fallback_reason: str | None = None
        if self.prefer_native:
            native_res = self.try_native_blood_fast_path(dag_plan, context=ctx)
            if isinstance(native_res, Mapping):
                if native_res.get("used_native") is True:
                    native_steps = native_res.get("steps") or []
                    node_by_id = {n.id: n for n in dag_plan.nodes}
                    n_receipts = [
                        NodeExecutionReceipt(
                            node_id=str(s.get("id", "")),
                            node_kind=node_by_id[str(s.get("id", ""))].kind
                            if str(s.get("id", "")) in node_by_id
                            else str(s.get("kind", "det")),
                            wave_index=0,
                            execution_tier="tier0_native_blood",
                            status="ok" if s.get("ok") else "error",
                            latency_ms=float(native_res.get("native_elapsed_ms") or 0.0)
                            / max(1, len(native_steps)),
                            output=s.get("output"),
                            error=str(s["error"]) if s.get("error") else None,
                            backend=_NATIVE_BLOOD_BACKEND,
                        )
                        for s in native_steps
                        if isinstance(s, Mapping)
                    ]
                    overall_native = "ok" if native_res.get("ok") else "error"
                    return self._finalize_receipt(
                        plan=dag_plan,
                        status=overall_native,
                        started_at_utc=started_at_utc,
                        t0=t0,
                        adaptive_concurrency=adaptive_concurrency,
                        wave_count=1 if n_receipts else 0,
                        node_receipts=n_receipts,
                        breaker_results=all_breaker_dicts,
                        error=str(native_res["error"]) if native_res.get("error") else None,
                        native_blood=True,
                        native_fallback_reason=None,
                        frontier_verification=frontier_verification,
                    )
                native_fallback_reason = str(
                    native_res.get("fallback_reason") or "native_fallback"
                )
            else:
                native_fallback_reason = "nodes_incompatible"
        else:
            native_fallback_reason = "prefer_native_disabled"

        waves = compute_execution_waves(dag_plan)
        node_receipts: list[NodeExecutionReceipt] = []
        outputs: dict[str, Any] = {}
        completed_ids: set[str] = set()
        skipped_ids: set[str] = set()
        g8_verdicts_collected: list[str] = []

        for wave_index, wave_nodes in enumerate(waves):
            if len(wave_nodes) == 1:
                wave_results = [
                    self._execute_node(
                        wave_nodes[0], wave_index=wave_index, context=ctx,
                        outputs=outputs, completed_ids=completed_ids, skipped_ids=skipped_ids,
                    )
                ]
            else:
                with ThreadPoolExecutor(max_workers=effective_workers) as pool:
                    futures = [
                        pool.submit(
                            self._execute_node, node, wave_index=wave_index, context=dict(ctx),
                            outputs=dict(outputs), completed_ids=set(completed_ids), skipped_ids=set(skipped_ids),
                        )
                        for node in wave_nodes
                    ]
                    wave_results = [f.result() for f in futures]

            for node, (receipt, new_skips) in zip(wave_nodes, wave_results):
                node_receipts.append(receipt)
                all_breaker_dicts.extend(receipt.breaker_results)
                outputs[node.id] = receipt.output
                if receipt.status in {"ok", "verified_noop"}:
                    completed_ids.add(node.id)
                skipped_ids.update(new_skips)
                g8_verdicts_collected.extend(_extract_g8_verdicts(node.spec))
                g8_verdicts_collected.extend(_extract_g8_verdicts(receipt.output))

        g8_summary: dict[str, Any] | None = None
        if g8_verdicts_collected:
            reduced = reduce_g8_verdicts(g8_verdicts_collected)
            g8_summary = reduced.to_dict() if hasattr(reduced, "to_dict") else dict(reduced)  # type: ignore[arg-type]

        statuses = {r.status for r in node_receipts}
        overall = "error" if "error" in statuses else ("blocked" if "blocked" in statuses else ("escalated" if "escalated" in statuses else "ok"))

        run_id = f"{dag_plan.plan_id}-{uuid.uuid4().hex[:12]}"
        merkle_ledger = self._record_frontier_merkle_ledger(
            plan=dag_plan,
            node_receipts=node_receipts,
            run_id=run_id,
            status=overall,
        )
        causal_blame = (
            self._compute_frontier_causal_blame(
                plan=dag_plan,
                node_receipts=node_receipts,
                run_id=run_id,
            )
            if overall == "error"
            else None
        )

        return self._finalize_receipt(
            plan=dag_plan, status=overall, started_at_utc=started_at_utc, t0=t0,
            adaptive_concurrency=adaptive_concurrency, wave_count=len(waves),
            node_receipts=node_receipts, breaker_results=all_breaker_dicts, g8_verdict=g8_summary,
            native_blood=False,
            native_fallback_reason=native_fallback_reason,
            frontier_verification=frontier_verification,
            merkle_ledger=merkle_ledger,
            causal_blame=causal_blame,
        )

    def _execute_node(
        self,
        node: DagNode,
        *,
        wave_index: int,
        context: Mapping[str, Any],
        outputs: Mapping[str, Any],
        completed_ids: set[str],
        skipped_ids: set[str],
    ) -> tuple[NodeExecutionReceipt, set[str]]:
        t0 = time.perf_counter()
        new_skips: set[str] = set()
        node_breakers: list[dict[str, Any]] = []

        if node.id in skipped_ids:
            return _mk_receipt(node, wave_index, "tier0_det", "skipped", t0), new_skips

        hybrid_anchor = _extract_hybrid_anchor(node)
        blocked, block_reason = is_tier_b_blocked_step(_build_step_proxy(node, hybrid_anchor))
        if blocked:
            if self.raise_on_block:
                raise TierBBlockedError(f"Node {node.id!r} blocked by Tier-B gate: {block_reason}")
            return _mk_receipt(node, wave_index, "tier0_det", "blocked", t0, error=block_reason), new_skips

        # G4 author loop check
        diff_hashes = node.spec.get("diff_hashes", context.get("diff_hashes"))
        already_satisfied = bool(node.spec.get("already_satisfied", context.get("already_satisfied", False)))
        if diff_hashes is not None or already_satisfied:
            g4 = check_g4_author_loop(
                diff_hashes=tuple(diff_hashes) if diff_hashes is not None else (),
                already_satisfied=already_satisfied,
            )
            node_breakers.append(g4.to_dict())
            if g4.status == "VERIFIED_NOOP":
                return _mk_receipt(node, wave_index, "tier0_det", "verified_noop", t0, node_breakers, output={"exit_code": 0, "status": "VERIFIED_NOOP"}), new_skips
            if g4.status == "TRIP":
                if self.raise_on_block:
                    raise BreakerTrippedError(f"Node {node.id!r} tripped G4: {g4.reason}", breaker_result=g4)
                return _mk_receipt(node, wave_index, "tier0_det", "blocked", t0, node_breakers, error=g4.reason), new_skips

        # G2 retry-cause check
        cause_sig = node.spec.get("cause_signature", context.get("cause_signature"))
        if self.tracker is not None or cause_sig is not None or self.cause_counts is not None:
            g2 = check_g2_retry_cause(
                tracker=self.tracker,
                cause_signature=str(cause_sig) if cause_sig is not None else None,
                cause_counts=self.cause_counts,
                max_aborts=self.max_aborts,
                max_same_cause=self.max_same_cause,
            )
            node_breakers.append(g2.to_dict())
            if g2.status == "TRIP":
                if self.raise_on_block:
                    raise BreakerTrippedError(f"Node {node.id!r} tripped G2: {g2.reason}", breaker_result=g2)
                return _mk_receipt(node, wave_index, "tier0_det", "blocked", t0, node_breakers, error=g2.reason), new_skips

        try:
            kind = node.kind
            if kind == "jev_s1" or (hybrid_anchor is not None and hybrid_anchor.node_tier == "system1_jev"):
                return self._run_jev_s1_node(node, wave_index=wave_index, context=context, node_breakers=node_breakers, t0=t0), new_skips
            if kind == "embedded_s2":
                return self._run_embedded_s2_node(node, wave_index=wave_index, context=context, outputs=outputs, node_breakers=node_breakers, t0=t0), new_skips
            if kind == "agentic_explore":
                return self._run_agentic_explore_node(node, wave_index=wave_index, context=context, outputs=outputs, node_breakers=node_breakers, t0=t0), new_skips
            if kind == "escalate_s2":
                return self._run_escalate_s2_node(node, wave_index=wave_index, context=context, node_breakers=node_breakers, t0=t0), new_skips
            if kind == "multimodal_s2":
                return self._run_multimodal_s2_node(node, wave_index=wave_index, context=context, outputs=outputs, node_breakers=node_breakers, t0=t0), new_skips
            if kind == "ghost_hands_act":
                return self._run_ghost_hands_act_node(node, wave_index=wave_index, context=context, node_breakers=node_breakers, t0=t0), new_skips
            if kind == "det":
                det_out = self._run_det_node(node, context)
                _validate_node_output(det_out, path=f"node[{node.id!r}].output")
                return _mk_receipt(node, wave_index, "tier0_det", "ok", t0, node_breakers, output=det_out), new_skips
            if kind == "call":
                out, err, meta = self._run_call_node(node, context)
                return _mk_receipt(
                    node, wave_index, "subplaybook", "error" if err else "ok", t0, node_breakers,
                    tokens_used=int(meta.get("tokens_used", 0)),
                    estimated_cost_usd=float(meta.get("estimated_cost_usd", 0.0)),
                    output=out, error=err, cache_hit=bool(meta.get("cache_hit", False)),
                ), new_skips
            if kind == "race":
                raw_arms = node.spec.get("arms", ())
                arms = {name: self.callables[name] for name in raw_arms if name in self.callables} if isinstance(raw_arms, Sequence) else {}
                out = run_speculative_race(
                    arms or self.callables, context,
                    quorum=int(node.spec.get("quorum", 1)),
                    timeout_s=node.spec.get("timeout_s"),
                )
                return _mk_receipt(node, wave_index, "tier1_speculative", "ok" if out.get("ok") else "error", t0, node_breakers, output=out), new_skips
            if kind == "speculate":
                fast_fn = self.callables.get(str(node.spec.get("fast", "")))
                deep_fn = self.callables.get(str(node.spec.get("deep", "")))
                if not callable(fast_fn) or not callable(deep_fn):
                    raise DagExecutionError(f"Speculate node {node.id!r} requires registered 'fast' and 'deep' callables")
                out = run_speculative_pair(
                    fast_fn, deep_fn, context,
                    confidence_threshold=float(node.spec.get("confidence_threshold", 0.85)),
                    timeout_s=node.spec.get("timeout_s"),
                    parallel_launch=bool(node.spec.get("parallel_launch", True)),
                )
                return _mk_receipt(node, wave_index, "tier1_speculative", "ok" if out.get("ok") else "error", t0, node_breakers, output=out), new_skips
            if kind == "seq":
                children = list(node.spec.get("children", ()))
                done = [c for c in children if c in completed_ids]
                pending = [c for c in children if c not in completed_ids]
                return _mk_receipt(node, wave_index, "tier1_local", "ok", t0, node_breakers, output={"children": children, "completed": done, "pending": pending}), new_skips
            if kind == "parallel":
                meta = resolve_adaptive_concurrency(requested=node.spec.get("requested_concurrency", self.requested_concurrency))
                return _mk_receipt(node, wave_index, "tier1_local", "ok", t0, node_breakers, output={"adaptive_concurrency": meta}), new_skips
            if kind == "branch":
                routes = node.spec.get("routes", {})
                selected_key = str(_evaluate_condition(node.spec.get("condition"), context, outputs))
                selected_target = routes.get(selected_key) if isinstance(routes, Mapping) else None
                if isinstance(routes, Mapping):
                    new_skips.update(
                        target for key, target in routes.items()
                        if str(key) != selected_key and isinstance(target, str) and target != selected_target
                    )
                return _mk_receipt(node, wave_index, "tier1_local", "ok", t0, node_breakers, output={"selected_key": selected_key, "selected_target": selected_target}), new_skips
            if kind == "map":
                items = list(node.spec.get("items", context.get(node.spec.get("items_key", "items"), ())))
                fn_name = node.spec.get("callable")
                fn = self.callables.get(fn_name) if isinstance(fn_name, str) else None
                if HAS_SMARTSCRIPT_DEPOT and _DepotMap is not None and _DepotInvoke is not None and callable(fn):
                    res = _DepotMap(_DepotInvoke("local", fn=fn))(items, _DepotExecContext(inputs=dict(context)))
                    mapped = list(res.value) if res.value is not None else []
                else:
                    mapped = [fn(item) if callable(fn) else item for item in items]
                return _mk_receipt(node, wave_index, "tier1_local", "ok", t0, node_breakers, output={"items": mapped, "count": len(mapped)}), new_skips
            if kind == "try_fallback":
                has_committed = bool(node.spec.get("has_committed", False))
                post_commit_deopt = bool(node.spec.get("post_commit_deopt", False))
                primary, fallback = node.spec.get("primary"), node.spec.get("fallback")
                primary_fn = self.callables.get(primary) if isinstance(primary, str) else None
                fallback_fn = self.callables.get(fallback) if isinstance(fallback, str) else None
                try:
                    if not callable(primary_fn):
                        raise DagExecutionError(f"Primary callable {primary!r} not found")
                    out = _invoke_callable(primary_fn, context)
                    return _mk_receipt(node, wave_index, "tier1_local", "ok", t0, node_breakers, output={"branch": "primary", "value": out}), new_skips
                except Exception as exc:
                    if has_committed and not post_commit_deopt:
                        raise DagExecutionError(f"Node {node.id!r} failed after commit without post_commit_deopt: {exc}") from exc
                    if not callable(fallback_fn):
                        raise
                    out = _invoke_callable(fallback_fn, context)
                    return _mk_receipt(node, wave_index, "tier1_local", "ok", t0, node_breakers, output={"branch": "fallback", "value": out}), new_skips
            return _mk_receipt(node, wave_index, "tier0_det", "error", t0, node_breakers, error=f"Unsupported node kind: {kind!r}"), new_skips
        except (TierBBlockedError, BreakerTrippedError):
            raise
        except Exception as exc:  # noqa: BLE001
            return _mk_receipt(node, wave_index, "tier0_det", "error", t0, node_breakers, error=f"{type(exc).__name__}: {exc}"), new_skips

    def _run_det_node(self, node: DagNode, context: Mapping[str, Any]) -> Any:
        return _run_det_node_impl(self, node, context)

    def _run_call_node(self, node: DagNode, context: Mapping[str, Any]) -> tuple[Any, str | None, dict[str, Any]]:
        return _run_call_node_impl(self, node, context)

    def _run_jev_s1_node(self, node: DagNode, *, wave_index: int, context: Mapping[str, Any], node_breakers: list[dict[str, Any]], t0: float) -> NodeExecutionReceipt:
        return _run_jev_s1_node_impl(self, node, wave_index=wave_index, context=context, node_breakers=node_breakers, t0=t0)

    def _run_embedded_s2_node(self, node: DagNode, *, wave_index: int, context: Mapping[str, Any], outputs: Mapping[str, Any], node_breakers: list[dict[str, Any]], t0: float) -> NodeExecutionReceipt:
        return _run_embedded_s2_node_impl(self, node, wave_index=wave_index, context=context, outputs=outputs, node_breakers=node_breakers, t0=t0)

    def _run_agentic_explore_node(self, node: DagNode, *, wave_index: int, context: Mapping[str, Any], outputs: Mapping[str, Any], node_breakers: list[dict[str, Any]], t0: float) -> NodeExecutionReceipt:
        return _run_agentic_explore_node_impl(self, node, wave_index=wave_index, context=context, outputs=outputs, node_breakers=node_breakers, t0=t0)

    def _run_escalate_s2_node(self, node: DagNode, *, wave_index: int, context: Mapping[str, Any], node_breakers: list[dict[str, Any]], t0: float) -> NodeExecutionReceipt:
        return _run_escalate_s2_node_impl(self, node, wave_index=wave_index, context=context, node_breakers=node_breakers, t0=t0)

    def _run_multimodal_s2_node(self, node: DagNode, *, wave_index: int, context: Mapping[str, Any], outputs: Mapping[str, Any], node_breakers: list[dict[str, Any]], t0: float) -> NodeExecutionReceipt:
        return _run_multimodal_s2_node_impl(self, node, wave_index=wave_index, context=context, outputs=outputs, node_breakers=node_breakers, t0=t0)

    def _run_ghost_hands_act_node(self, node: DagNode, *, wave_index: int, context: Mapping[str, Any], node_breakers: list[dict[str, Any]], t0: float) -> NodeExecutionReceipt:
        return _run_ghost_hands_act_node_impl(self, node, wave_index=wave_index, context=context, node_breakers=node_breakers, t0=t0)


# ---------------------------------------------------------------------------
# Legacy SmartScriptRuntime step runner, executor, & shadow verifier
# ---------------------------------------------------------------------------


from fractalpus.strangler_cells.dag_executor_runtime_helpers import (
    ensure_default_smartscript_packs_seeded,  # noqa: F401
    execute_step,
    execute_step_once,
    get_skill_status,
    get_stats,
    render_step_params,
    retire_skill,
    run_canary_recovery,
    shadow_verify_skill,
    update_capability_index,
    validate_inputs,
    verify_deterministic_replay,
)


def run_skill(
    runtime: Any, skill_id: str, inputs: dict[str, Any], *, version: int | None = None,
    auto_heal: bool = False, dry_run: bool = False, execution_id: str | None = None,
    provenance: str | None = None, ledger_path: Path | str | None = None,
    require_live_provenance: bool = True, repo_root: Path | str | None = None,
    cerebellum_dir: Path | str | None = None,
) -> Any:
    from fractalpus.smartscripts.healer import _health_lock, _read_state_file
    from fractalpus.smartscripts.recorder import (
        PROVENANCE_SYNTHETIC,
        emit_capability_ledger_event,
    )
    from fractalpus.smartscripts.runtime_cells.failure_classifier import (
        _RUNNABLE_HEALTH_STATES,
        FAILURE_CLASS_POST_COMMIT_NONFATAL,
        FAILURE_CLASS_STRUCTURAL_DRIFT,
        _dispatch_state,
        _has_live_work,
        _has_non_skipped_live_step,
        _is_trivial_noop_step,
        classify_execution_failure,
        is_half_open_probe_due,
    )
    from fractalpus.smartscripts.runtime_cells.receipts import (
        SmartScriptExecutionReceipt,
    )
    from fractalpus.smartscripts.runtime_cells.store import (
        _atomic_write_json,
        _resolve_repo_root,
    )

    t_start, exec_id = time.perf_counter(), execution_id or uuid.uuid4().hex
    target_ledger = Path(ledger_path) if ledger_path is not None else runtime.ledger_path

    def record_invocation() -> str:
        kw: dict[str, Any] = {"capability_id": skill_id, "state": "invoked", "kind": "smartscript", "detail": {"version": version}, "execution_id": exec_id}
        if provenance is not None:
            kw["provenance"] = provenance
        return emit_capability_ledger_event(target_ledger, **kw)["event_id"]

    def record_execution() -> str:
        return emit_capability_ledger_event(target_ledger, capability_id=manifest.skill_id, state="executed", kind="smartscript", detail={"version": manifest.version}, execution_id=exec_id, parent_event_id=invoked_event_id, provenance=effective_provenance)["event_id"]

    plan_dry_run = bool(dry_run)
    is_dry_run = plan_dry_run or (isinstance(inputs, dict) and inputs.get("dry_run") is True)
    is_jit = skill_id.lower().startswith("jit-")
    try:
        manifest, manifest_path, script_path = runtime.store.load_manifest(skill_id, version)
        if manifest.skill_id != skill_id:
            raise ValueError("manifest skill_id does not match requested skill")
    except (FileNotFoundError, ValueError) as exc:
        return runtime._make_failure_receipt(
            skill_id=skill_id, version=int(version) if version is not None else 0, workflow_name=skill_id,
            fallback_reason="load_failed", t_start=t_start, dry_run=is_dry_run,
            error_details={"message": f"{type(exc).__name__}: {exc}"}, execution_id=exec_id,
            parent_event_id=None if is_dry_run or is_jit else record_invocation(), provenance=provenance, ledger_path=target_ledger,
        )

    if (
        not is_dry_run
        and not (isinstance(inputs, dict) and "dry_run" in inputs)
        and any(getattr(s, "name", None) == "dry_run" and getattr(s, "default", None) is True for s in (manifest.input_schema or ()))
    ):
        is_dry_run = True

    invoked_event_id = None if is_dry_run or is_jit else record_invocation()
    preflight_failure = partial(runtime._make_failure_receipt, dry_run=is_dry_run, t_start=t_start, execution_id=exec_id, parent_event_id=invoked_event_id, provenance=provenance, ledger_path=target_ledger)
    sdir = runtime.store.skill_dir(skill_id)
    health_target = (sdir, manifest.version if version is None else None)
    state, health = _dispatch_state(*health_target)
    if state not in _RUNNABLE_HEALTH_STATES:
        return preflight_failure(skill_id=skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason=f"health_{state}", error_details={"health_state": state, "consecutive_failures": health.get("consecutive_failures", 0), "last_failure_reason": health.get("last_failure_reason", "")})
    if not is_dry_run and state == "degraded" and is_half_open_probe_due(health):
        try:
            with _health_lock(sdir):
                cur_health = _read_state_file(sdir / "health.json")
                cur_health.update({"half_open_probe": True, "last_probe_utc": _utc_now_iso()})
                _atomic_write_json(sdir / "health.json", cur_health)
        except OSError:
            pass

    effective_provenance = provenance or manifest.provenance
    if (require_live_provenance or is_jit) and (manifest.provenance == PROVENANCE_SYNTHETIC or provenance == PROVENANCE_SYNTHETIC):
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="synthetic_provenance_rejected", error_details={"policy": "NC-RSI-2", "manifest_provenance": manifest.provenance, "run_provenance": provenance}, provenance=effective_provenance)

    step_effects, commit_point_index = [classify_step_effect(s) for s in manifest.steps], compute_commit_point_index(manifest.steps)
    if not manifest.enabled:
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="skill_disabled")
    if manifest.rollback_disabled:
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="rollback_disabled", error_details={"rollback_reason": manifest.rollback_reason})
    ok, integrity_reason = manifest.verify_integrity(script_path)
    if not ok:
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="integrity_failed", error_details={"reason": integrity_reason})
    valid_inputs, effective_inputs, input_err = runtime._validate_inputs(manifest, inputs)
    if not valid_inputs:
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="input_validation_failed", error_details={"reason": input_err})
    pre_ctx: dict[str, Any] = {"inputs": effective_inputs, "outputs": {}}
    for cond in manifest.preconditions:
        cond_ok, cond_reason = _evaluate_skill_condition(cond, pre_ctx)
        if not cond_ok:
            return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="precondition_failed", error_details={"reason": cond_reason, "field_path": cond.field_path})

    def _supports_preview(m: Any) -> bool:
        return bool(m.steps) and any(getattr(s, "name", None) == "dry_run" for s in (m.input_schema or ())) and all(
            any(tok in json.dumps(st.params, default=str) for tok in ("{{dry_run}}", "{{inputs.dry_run}}", "{dry_run}", "{inputs.dry_run}")) for st in m.steps
        )

    if plan_dry_run or (is_dry_run and not _supports_preview(manifest)):
        planned_steps: list[dict[str, Any]] = []
        for step in manifest.steps:
            if step.when is not None and not _evaluate_skill_condition(step.when, {"inputs": effective_inputs, "outputs": {}, "steps": []})[0]:
                planned_steps.append({"step_index": step.step_index, "skipped": True, "kind": step.step_kind})
                continue
            try:
                rp = runtime.render_step_params(step.params, effective_inputs, [], defer_unresolved_steps=True)
            except (KeyError, IndexError) as exc:
                return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="template_render_failed", failed_step_index=step.step_index, error_details={"message": f"{type(exc).__name__}: {exc}"})
            planned_steps.append({"step_index": step.step_index, "skipped": False, "kind": step.step_kind, "params": rp})
        dry_receipt = SmartScriptExecutionReceipt(
            receipt_id=uuid.uuid4().hex, timestamp_utc=_utc_now_iso(), skill_id=manifest.skill_id, version=manifest.version,
            workflow_name=manifest.workflow_name, execution_mode="dry_run", hit_or_miss="dry_run", success=True,
            healed=False, healed_to_version=None, fallback_to_system2=False, fallback_reason=None, failed_step_index=None,
            error_details=None, step_outputs=[], outputs={"dry_run": True, "planned_steps": planned_steps},
            latency_ms=(time.perf_counter() - t_start) * 1000.0, tokens_used=0, baseline_tokens_saved=0, tokens_saved_est=0,
        )
        return runtime._record_receipt(dry_receipt, execution_id=exec_id, provenance=effective_provenance, ledger_path=target_ledger)

    if not manifest.steps:
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="empty_steps_rejected", error_details={"policy": "AG-RSI-1", "reason": "manifest has zero steps"}, provenance=effective_provenance)

    jit_root = _resolve_repo_root(runtime.store.store_dir, repo_root).resolve() if is_jit else None
    step_outputs: list[dict[str, Any]] = []
    aggregate_outputs: dict[str, Any] = {}
    total_tokens = 0

    def _finish_healed(heal_result: Any, combined_outputs: list[dict[str, Any]], parent_ev: str | None) -> Any:
        healed_ver, healed_mpath = getattr(heal_result, "new_version", None), getattr(heal_result, "new_manifest_path", None)
        if _has_live_work(combined_outputs):
            runtime._update_health_on_success(manifest.skill_id, int(healed_ver) if healed_ver is not None else manifest.version, manifest=None if healed_ver is not None else manifest, manifest_path=Path(healed_mpath) if healed_mpath else manifest_path)
        rec = SmartScriptExecutionReceipt(
            receipt_id=uuid.uuid4().hex, timestamp_utc=_utc_now_iso(), skill_id=manifest.skill_id, version=manifest.version,
            workflow_name=manifest.workflow_name, execution_mode="system1_healed", hit_or_miss="healed", success=True,
            healed=True, healed_to_version=healed_ver, fallback_to_system2=False, fallback_reason=None, failed_step_index=None,
            error_details=None, step_outputs=combined_outputs, outputs=deepcopy(getattr(heal_result, "outputs", aggregate_outputs)),
            latency_ms=(time.perf_counter() - t_start) * 1000.0, tokens_used=total_tokens,
            execution_id=exec_id, parent_event_id=parent_ev, provenance=effective_provenance, ledger_path=str(target_ledger),
        )
        recorded = runtime._record_receipt(rec, execution_id=exec_id, parent_event_id=parent_ev, provenance=effective_provenance, ledger_path=target_ledger)
        if not is_dry_run:
            _record_live_cerebellum_trajectory(runtime=runtime, manifest=manifest, effective_inputs=effective_inputs, step_outputs=combined_outputs, aggregate_outputs=getattr(heal_result, "outputs", aggregate_outputs), receipt=recorded, provenance=effective_provenance, cerebellum_dir=cerebellum_dir, repo_root=repo_root)
        return recorded

    for step_pos, step in enumerate(manifest.steps):
        context: dict[str, Any] = {"inputs": effective_inputs, "outputs": aggregate_outputs, "steps": step_outputs}
        if is_jit:
            context["jit_root"] = jit_root
        if step.when is not None and not _evaluate_skill_condition(step.when, context)[0]:
            step_outputs.append({"step_index": step.step_index, "skipped": True, "outputs": {}, "exit_code": 0, "succeeded": True})
            continue
        try:
            resolved_params = runtime.render_step_params(step.params, effective_inputs, step_outputs)
        except (KeyError, IndexError) as exc:
            return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="template_render_failed", failed_step_index=step.step_index, error_details={"message": f"{type(exc).__name__}: {exc}"}, step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, provenance=effective_provenance)
        rendered_step = deepcopy(step)
        rendered_step.params = resolved_params
        result = runtime.execute_step(rendered_step, resolved_params, context, health_target=health_target)
        if is_jit and not is_dry_run and invoked_event_id is None and context.get("shell_started"):
            invoked_event_id = record_invocation()
        step_outputs.append(result)
        if result.get("health_veto"):
            return preflight_failure(skill_id=skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason=result["health_veto"], failed_step_index=step.step_index, step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens)
        total_tokens += int(result.get("tokens_used", 0))
        if isinstance(result.get("outputs"), dict):
            aggregate_outputs.update(result["outputs"])

        if not result.get("succeeded") and not step.optional:
            if is_dry_run:
                return runtime._make_failure_receipt(
                    skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name,
                    fallback_reason="step_failed", t_start=t_start, dry_run=True, failed_step_index=step.step_index,
                    error_details={"exit_code": result.get("exit_code"), "error_message": result.get("error_message", ""), "stderr": result.get("stderr", ""), "step_effect": step_effects[step.step_index] if step.step_index < len(step_effects) else None},
                    step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens,
                    execution_id=exec_id, parent_event_id=invoked_event_id, provenance=effective_provenance, ledger_path=target_ledger,
                )
            failure_class = classify_execution_failure(
                exit_code=int(result["exit_code"]) if result.get("exit_code") is not None else None,
                error_message=str(result.get("error_message", "")), stderr=str(result.get("stderr", "")), stdout=str(result.get("stdout", "")),
                outputs=result.get("outputs") if isinstance(result.get("outputs"), Mapping) else None,
                step_kind=step.step_kind, skill_id=manifest.skill_id, failed_step_index=step.step_index, commit_point_index=commit_point_index,
            )
            if failure_class == FAILURE_CLASS_POST_COMMIT_NONFATAL:
                warning_msg = str((result.get("outputs") or {}).get("partial_cleanup_warning") or (result.get("outputs") or {}).get("error") or result.get("stderr") or result.get("error_message") or "post_commit_nonfatal_cleanup_warning")
                logger.warning("SmartScript %s step %s encountered POST_COMMIT_NONFATAL warning: %s", manifest.skill_id, step.step_index, warning_msg)
                result.update({"exit_code": 0, "succeeded": True, "error_message": ""})
                result.setdefault("outputs", {}).update({"exit_code": 0, "partial_cleanup_warning": warning_msg, "post_commit_nonfatal": True})
                if not _is_trivial_noop_step(step, resolved_params):
                    result["baseline_tokens"] = max(0, int(step.avg_tokens_used))
                aggregate_outputs.update(result["outputs"])
                continue

            can_auto_heal = bool(auto_heal) and version is None and not is_dry_run
            active_healer = runtime.healer
            should_heal = can_auto_heal and (not is_jit or context.get("shell_started"))
            if active_healer is None and failure_class == FAILURE_CLASS_STRUCTURAL_DRIFT and should_heal:
                from fractalpus.smartscripts.healer import SelfHealingEngine

                active_healer = SelfHealingEngine()
            if should_heal and active_healer is not None:
                from fractalpus.smartscripts.healer import StepFailureContext

                heal_result = active_healer.heal_and_resume(
                    runtime, manifest,
                    StepFailureContext(skill_id=manifest.skill_id, version=manifest.version, failed_step_index=step.step_index, failed_step=step, resolved_params=resolved_params, inputs=effective_inputs, prior_step_outputs=list(step_outputs[:-1]), exit_code=int(result.get("exit_code", 1)), stdout=str(result.get("stdout", "")), stderr=str(result.get("stderr", "")), error_message=str(result.get("error_message", "")), postcondition_violations=[], jit_root=jit_root),
                    effective_inputs,
                )
                total_tokens += int(getattr(heal_result, "tokens_used", 0) or 0)
                if getattr(heal_result, "healed", False):
                    return _finish_healed(heal_result, list(getattr(heal_result, "step_outputs", []) or step_outputs), record_execution())
                if auto_heal and runtime.healer is not None:
                    heal_reason = str(getattr(heal_result, "error_message", "") or getattr(heal_result, "repair_reason", "") or "heal_failed")
                    runtime._update_health_on_failure(manifest.skill_id, manifest.version, heal_reason, manifest=manifest, manifest_path=manifest_path, failure_class=failure_class, exit_code=int(result["exit_code"]) if result.get("exit_code") is not None else None, stderr=str(result.get("stderr", "")), stdout=str(result.get("stdout", "")), outputs=result.get("outputs") if isinstance(result.get("outputs"), Mapping) else None, step_kind=step.step_kind, step_timeout_s=step.timeout_s)
                    return runtime._make_failure_receipt(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason=heal_reason, t_start=t_start, failed_step_index=step.step_index, error_details={"error_message": result.get("error_message", ""), "heal_reason": heal_reason, "failure_class": failure_class}, step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, execution_id=exec_id, parent_event_id=invoked_event_id, provenance=effective_provenance, ledger_path=target_ledger)

            ht, cf, _ = runtime._update_health_on_failure(manifest.skill_id, manifest.version, str(result.get("error_message", "step_failed")), manifest=manifest, manifest_path=manifest_path, failure_class=failure_class, exit_code=int(result["exit_code"]) if result.get("exit_code") is not None else None, stderr=str(result.get("stderr", "")), stdout=str(result.get("stdout", "")), outputs=result.get("outputs") if isinstance(result.get("outputs"), Mapping) else None, step_kind=step.step_kind, step_timeout_s=step.timeout_s)
            return runtime._make_failure_receipt(
                skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="step_failed", t_start=t_start, failed_step_index=step.step_index,
                error_details={"exit_code": result.get("exit_code"), "error_message": result.get("error_message", ""), "stderr": result.get("stderr", ""), "failure_class": failure_class, "step_effect": step_effects[step.step_index] if step.step_index < len(step_effects) else None},
                step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, execution_id=exec_id, parent_event_id=invoked_event_id, provenance=effective_provenance, ledger_path=target_ledger,
                deopt_payload=runtime._emit_deopt_bailout(skill_id=manifest.skill_id, version=manifest.version, failed_step_index=step.step_index, commit_point_index=commit_point_index, failed_assertion=str(result.get("error_message", "step_failed")), stdout_excerpt=str(result.get("stdout", "")), stderr_excerpt=str(result.get("stderr", "")), health_transition=ht, consecutive_failures=cf, manifest=manifest, repo_root=repo_root, executed_steps=manifest.steps[: step_pos + 1]),
            )

    if not _has_non_skipped_live_step(step_outputs):
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="no_live_steps_executed", step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, provenance=effective_provenance)
    if not _has_live_work(step_outputs):
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="trivial_noop_step_rejected", error_details={"policy": "AG-RSI-1"}, step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, provenance=effective_provenance)
    if is_jit and not is_dry_run and invoked_event_id is None:
        return runtime._make_failure_receipt(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="no_steps_executed", t_start=t_start, step_outputs=step_outputs, execution_id=exec_id, ledger_path=target_ledger)

    executed_event_id = None if is_dry_run else record_execution()
    post_ctx = {"inputs": effective_inputs, "outputs": aggregate_outputs, "steps": step_outputs}
    violations = [r for cond in manifest.postconditions for ok_c, r in (_evaluate_skill_condition(cond, post_ctx),) if not ok_c]
    if violations:
        if is_dry_run:
            return runtime._make_failure_receipt(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="postcondition_failed", t_start=t_start, dry_run=True, error_details={"violations": violations}, step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, execution_id=exec_id, parent_event_id=executed_event_id or invoked_event_id, provenance=effective_provenance, ledger_path=target_ledger)
        if auto_heal and version is None and runtime.healer is not None and manifest.steps:
            from fractalpus.smartscripts.healer import StepFailureContext

            last = manifest.steps[-1]
            heal_result = runtime.healer.heal_and_resume(runtime, manifest, StepFailureContext(skill_id=manifest.skill_id, version=manifest.version, failed_step_index=last.step_index, failed_step=last, resolved_params=last.params, inputs=effective_inputs, prior_step_outputs=list(step_outputs[:-1]), exit_code=0, stdout="", stderr="; ".join(violations), error_message="postcondition_failed", postcondition_violations=violations, jit_root=jit_root), effective_inputs)
            total_tokens += int(getattr(heal_result, "tokens_used", 0) or 0)
            if getattr(heal_result, "healed", False):
                return _finish_healed(heal_result, list(getattr(heal_result, "step_outputs", step_outputs)), executed_event_id)
        pmsg = f"postcondition_failed: {'; '.join(violations)}"
        commit_step_succeeded = (
            commit_point_index is not None
            and any(
                isinstance(s, Mapping)
                and s.get("step_index") == commit_point_index
                and s.get("succeeded") is True
                for s in step_outputs
            )
        )
        if commit_step_succeeded:
            logger.warning(
                "SmartScript %s postcondition failed after commit step %s succeeded; reconciling idempotently: %s",
                manifest.skill_id,
                commit_point_index,
                pmsg,
            )
            aggregate_outputs["post_commit_reconciled"] = True
            aggregate_outputs["post_commit_nonfatal_violations"] = list(violations)
        else:
            ht, cf, _ = runtime._update_health_on_failure(manifest.skill_id, manifest.version, pmsg, manifest=manifest, manifest_path=manifest_path)
            return runtime._make_failure_receipt(
                skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="postcondition_failed", t_start=t_start, error_details={"violations": violations}, step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, execution_id=exec_id, parent_event_id=executed_event_id or invoked_event_id, provenance=effective_provenance, ledger_path=target_ledger,
                deopt_payload=runtime._emit_deopt_bailout(skill_id=manifest.skill_id, version=manifest.version, failed_step_index=manifest.steps[-1].step_index if manifest.steps else 0, commit_point_index=commit_point_index, failed_assertion=pmsg, stdout_excerpt="", stderr_excerpt="; ".join(violations), health_transition=ht, consecutive_failures=cf, manifest=manifest, repo_root=repo_root, executed_steps=manifest.steps),
            )

    if not is_dry_run:
        runtime._update_health_on_success(manifest.skill_id, manifest.version, manifest=manifest, manifest_path=manifest_path)
    receipt = SmartScriptExecutionReceipt(
        receipt_id=uuid.uuid4().hex, timestamp_utc=_utc_now_iso(), skill_id=manifest.skill_id, version=manifest.version,
        workflow_name=manifest.workflow_name, execution_mode="dry_run" if is_dry_run else "system1",
        hit_or_miss="dry_run" if is_dry_run else "hit", success=True, healed=False, healed_to_version=None,
        fallback_to_system2=False, fallback_reason=None, failed_step_index=None, error_details=None,
        step_outputs=step_outputs, outputs=aggregate_outputs, latency_ms=(time.perf_counter() - t_start) * 1000.0,
        tokens_used=total_tokens, provenance=effective_provenance,
    )
    recorded = runtime._record_receipt(receipt, execution_id=exec_id, parent_event_id=executed_event_id, provenance=effective_provenance, ledger_path=target_ledger)
    if not is_dry_run:
        _emit_smartscript_live_receipt(
            script_id=manifest.skill_id,
            status="ok",
            cost_usd=0.0,
            tokens_used=total_tokens,
            native_blood=bool(getattr(recorded, "native_blood", False)),
            elapsed_ms=float(getattr(recorded, "latency_ms", 0.0)),
            timestamp_utc=getattr(recorded, "timestamp_utc", None),
            store_dir=runtime.store.store_dir,
            repo_root=repo_root,
        )
        _record_live_cerebellum_trajectory(runtime=runtime, manifest=manifest, effective_inputs=effective_inputs, step_outputs=step_outputs, aggregate_outputs=aggregate_outputs, receipt=recorded, provenance=effective_provenance, cerebellum_dir=cerebellum_dir, repo_root=repo_root)
    return recorded





# ---------------------------------------------------------------------------
# CLI self-probe
# ---------------------------------------------------------------------------


def _run_verify_live() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        receipt_file = tmp_path / "dag_receipts.jsonl"
        plan = lift_plan({
            "schema_version": "smartscript.v2",
            "plan_id": "verify-live-dag",
            "nodes": [
                {"id": "det_a", "kind": "det", "depends_on": [], "spec": {"callable": "fn_a"}},
                {"id": "det_b", "kind": "det", "depends_on": [], "spec": {"callable": "fn_b"}},
                {"id": "jev_check", "kind": "jev_s1", "depends_on": ["det_a", "det_b"], "spec": {"wire_type": "noul", "questions": [{"id": "ok", "type": "noul", "prompt": "Is output valid?"}]}},
                {"id": "s2_esc", "kind": "escalate_s2", "depends_on": ["jev_check"], "spec": {"tier": "peer_sniper"}},
            ],
        })
        receipt = HybridDagExecutor(
            callables={"fn_a": lambda: {"branch": "a", "ok": True}, "fn_b": lambda: {"branch": "b", "ok": True}},
            receipt_path=receipt_file,
        ).execute(plan, context={"state": {"probe": True}})
        g1_trip = check_g1_preflight(worktree_path=tmp_path / "does-not-exist-worktree")
        tier_b_blocked, _ = is_tier_b_blocked_step(types.SimpleNamespace(action="cli", params={"command": "git push --force origin main"}, metadata={}, desktop_anchor=None, browser_anchor=None, cli_anchor=None, sub_playbook_anchor=None, hybrid_anchor=None))
        g4_trip = check_g4_author_loop(diff_hashes=["aaa", "aaa", "aaa"], max_repeats=2)
        parsed = [json.loads(ln) for ln in receipt_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        checks = {
            "wave_count_ge_3": receipt.wave_count >= 3,
            "receipt_jsonl_roundtrip": len(parsed) == 1 and parsed[0]["plan_id"] == "verify-live-dag",
            "g1_missing_worktree_trips": g1_trip.status == "TRIP",
            "tier_b_blocks_force_push": bool(tier_b_blocked),
            "g4_loop_trips": g4_trip.status == "TRIP",
            "backend_declared": receipt.backend in {"smartscript_depot", "fallback"},
        }
        return {"ok": all(checks.values()), "backend": _ACTIVE_BACKEND, "smartscript_depot_version": SMARTSCRIPT_DEPOT_VERSION, "checks": checks, "receipt": receipt.to_dict()}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hybrid smartscript.v2 DAG Executor")
    parser.add_argument("--verify-live", action="store_true", help="Run the live multi-wave DAG self-probe and emit JSON receipt.")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.verify_live:
        result = _run_verify_live()
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["ok"] else 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
