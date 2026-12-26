"""Procedural Cerebellum Auto-Compiler facade.

Thin backward-compatible facade delegating all implementation to the modular
cell package ``fractalpus.smartscripts.cerebellum_cells.compiler``.
"""

from __future__ import annotations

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
]
