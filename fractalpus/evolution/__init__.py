"""Production evolution package for Fractalpus."""

from __future__ import annotations

from fractalpus.evolution.dgm_lineage_tournament import (
    DGMLineageArchive,
    DGMNode,
    DGMSelectionConfig,
    LineageEdge,
    ParentSelectionReceipt,
    sigmoid,
)
from fractalpus.evolution.gepa_dgm_daemon import (
    DEFAULT_E_VALUE_THRESHOLD,
    SCHEMA_VERSION,
    VALID_VERDICTS,
    EvolutionDaemonConfig,
    EvolutionDaemonReport,
    EvolutionLedgerReceipt,
    ImmutableRailsCheckSummary,
    JevScoringReceipt,
    TraceIngestionSummary,
    ingest_production_traces,
    run_evolution_daemon,
    score_candidate_with_jev,
    trigger_auto_revert,
    verify_immutable_rails_gate,
)
from fractalpus.evolution.runtime import evolve_repo_strategies
from fractalpus.evolution.shinka_novelty_ucb1 import (
    DEFAULT_MUTATION_OPERATORS,
    BanditConfig,
    NoveltyDecision,
    ShinkaNoveltyConfig,
    ShinkaNoveltyFilter,
    UCB1OperatorBandit,
    extract_e_value_delta,
)
from fractalpus.evolution.shadow_worktree import (
    ShadowMutationResult,
    ShadowWorktree,
    ShadowWorktreeError,
    is_tier2_shadow_target,
    sanitize_shadow_id,
)

__all__: tuple[str, ...] = (
    "DEFAULT_E_VALUE_THRESHOLD",
    "DEFAULT_MUTATION_OPERATORS",
    "SCHEMA_VERSION",
    "VALID_VERDICTS",
    "BanditConfig",
    "DGMLineageArchive",
    "DGMNode",
    "DGMSelectionConfig",
    "EvolutionDaemonConfig",
    "EvolutionDaemonReport",
    "EvolutionLedgerReceipt",
    "ImmutableRailsCheckSummary",
    "JevScoringReceipt",
    "LineageEdge",
    "NoveltyDecision",
    "ParentSelectionReceipt",
    "ShadowMutationResult",
    "ShadowWorktree",
    "ShadowWorktreeError",
    "ShinkaNoveltyConfig",
    "ShinkaNoveltyFilter",
    "TraceIngestionSummary",
    "UCB1OperatorBandit",
    "evolve_repo_strategies",
    "extract_e_value_delta",
    "ingest_production_traces",
    "is_tier2_shadow_target",
    "run_evolution_daemon",
    "sanitize_shadow_id",
    "score_candidate_with_jev",
    "sigmoid",
    "trigger_auto_revert",
    "verify_immutable_rails_gate",
)
