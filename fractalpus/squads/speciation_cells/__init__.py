"""Drop-in cohesive cells backing ``fractalpus.squads.speciation_engine``."""

from __future__ import annotations

from fractalpus.squads.speciation_cells.fitness_scoring_cell import (
    compute_divergence_split_groups,
    evaluate_squad_fitness_impl,
    outcome_matches_squad,
)
from fractalpus.squads.speciation_cells.lineage_store_cell import (
    evaluate_and_promote_squad_candidate_impl,
    load_repo_outcomes_impl,
    persist_speciation_state,
    prune_underperformers_impl,
    read_jsonl_rows_safe,
    squad_to_overlay_records,
    verify_receipt_chain_safe,
)
from fractalpus.squads.speciation_cells.models_cell import (
    BLOOD_TOKENS,
    CLOUDFLARE_TOKENS,
    EXT_TO_LANGUAGE,
    GENERIC_DIRS,
    GENERIC_SLOT_SUFFIXES,
    GODOT_TOKENS,
    KNOWN_MANIFESTS,
    SECURITY_TOKENS,
    SKIP_DIRS,
    SLUG_RE,
    TOKEN_RE,
    WIN32_GH_TOKENS,
    JevClusteringReceipt,
    SpeciationAction,
    SpeciationReport,
    SquadFitnessMetrics,
    StackTelemetry,
)
from fractalpus.squads.speciation_cells.roster_routing_cell import (
    resolve_squad_for_task_impl,
    select_complementary_roster_impl,
)
from fractalpus.squads.speciation_cells.speciation_planner_cell import (
    birth_squad_impl,
    cluster_domains_with_jev_impl,
    run_speciation_cycle_impl,
    scan_repo_stack_telemetry_impl,
    specialize_and_split_impl,
)

__all__ = [
    "BLOOD_TOKENS",
    "CLOUDFLARE_TOKENS",
    "EXT_TO_LANGUAGE",
    "GENERIC_DIRS",
    "GENERIC_SLOT_SUFFIXES",
    "GODOT_TOKENS",
    "KNOWN_MANIFESTS",
    "SECURITY_TOKENS",
    "SKIP_DIRS",
    "SLUG_RE",
    "TOKEN_RE",
    "WIN32_GH_TOKENS",
    "JevClusteringReceipt",
    "SpeciationAction",
    "SpeciationReport",
    "SquadFitnessMetrics",
    "StackTelemetry",
    "birth_squad_impl",
    "cluster_domains_with_jev_impl",
    "compute_divergence_split_groups",
    "evaluate_and_promote_squad_candidate_impl",
    "evaluate_squad_fitness_impl",
    "load_repo_outcomes_impl",
    "outcome_matches_squad",
    "persist_speciation_state",
    "prune_underperformers_impl",
    "read_jsonl_rows_safe",
    "resolve_squad_for_task_impl",
    "run_speciation_cycle_impl",
    "scan_repo_stack_telemetry_impl",
    "select_complementary_roster_impl",
    "specialize_and_split_impl",
    "squad_to_overlay_records",
    "verify_receipt_chain_safe",
]
