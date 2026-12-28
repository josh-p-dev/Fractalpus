"""Fractalpus emergent specialization and squad synthesis package."""

from __future__ import annotations

from fractalpus.topology_ledger import LeakageError

from fractalpus.specialization._helpers import (
    _globs_overlap,
    _local_fit_score,
    _verify_disjoint_globs,
    normalize_task_family,
    partition_files_into_disjoint_globs,
    validate_all_registered_squads,
    validate_squad_blueprint_disjointness,
)
from fractalpus.specialization._storage import (
    _STORAGE_LOCKS,
    _locked_append_jsonl,
    _locked_read_jsonl,
    _locked_rewrite_jsonl,
    _storage_file_lock,
    _strict_locked_read_jsonl,
)
from fractalpus.specialization.archetypes import (
    BUILTIN_SPECIALIST_ARCHETYPES,
    _BUILTIN_ARCHETYPE_MAP,
    compose_archetype_overlay,
    get_builtin_archetype,
    list_builtin_archetypes,
)
from fractalpus.specialization.auto_evolver import evolve_store_live
from fractalpus.specialization.bai_racing import (
    BAIEliminationReceiptV1,
    NormalMixtureBAIRacer,
    ensure_placebo_arm,
)
from fractalpus.specialization.bandit import (
    ContextualSpecializationBandit,
    default_cold_start_priors,
    rank_role_overlay_tier_combos,
)
from fractalpus.specialization.calibration import (
    compute_brier_score,
    compute_dylan_importance,
    compute_ece_10bin,
    wilson_ci_95,
)
from fractalpus.specialization.constants import (
    CORE_WORKFLOW_ROLES,
    DEFAULT_ABSTAIN_THRESHOLD,
    DEFAULT_BASELINE_COST_USD,
    DEFAULT_STORE_DIR,
    JEV_HOSTED_MODEL_ID,
    JEV_HOSTED_PROFILE,
    JEV_INPUT_USD_PER_1M_TOKENS,
    JEV_INPUT_USD_PER_TOKEN,
    JEV_OUTPUT_USD_PER_1M_TOKENS,
    JEV_OUTPUT_USD_PER_TOKEN,
    JEV_PRICING_PROFILE_NAME,
    JEV_TEXT_LATENCY_P50_MS,
    JEV_VISION_LATENCY_P50_MS,
    JEV_VISION_LATENCY_P95_MS,
    MAX_RATIONALE_CHARS,
    VALID_COST_PROVENANCES,
    VALID_SQUAD_STATES,
    VALID_SQUAD_TOPOLOGIES,
    _DEFAULT_CHILD_ONLY_BANNED,
    _DEFAULT_TIER_MODELS,
    _DEFAULT_UNIVERSAL_BANNED,
    _HARD_MAX_OVERLAY_CHARS,
    _MIN_OVERLAY_CHARS,
    estimate_jev_hosted_cost_usd,
)
from fractalpus.specialization.domain_synthesis import (
    infer_task_family,
    probe_repo_stack,
)
from fractalpus.specialization.firewall import _check_overlay_boundary_firewall
from fractalpus.specialization.jev_scorer import score_candidates_with_hosted_jev
from fractalpus.specialization.live_persona_oracle import (
    DEFAULT_LOW_RELIABILITY_THRESHOLD,
    DEFAULT_PILOT_RECEIPT_REL,
    DEFAULT_SEEDED_FLAW_CASES,
    LOW_PERSONA_SENSITIVITY_WARNING,
    ORACLE_SCHEMA_VERSION,
    PILOT_SCHEMA_VERSION,
    PersonaArmSpec,
    SeededFlawCase,
    compute_table2_reliability,
    default_four_arms,
    run_persona_oracle_probe,
    run_table2_persona_sensitivity_pilot,
    stratified_persona_pairs,
)
from fractalpus.specialization.models import (
    AutoOverlayResolutionV1,
    BanditArmStateV1,
    ColdStartPrior,
    RankedSpecializationComboV1,
    RoleOutcomeEventV1,
    RoleScorecardV1,
    SelectionCandidateV1,
    SelectionReceiptV1,
    SpecialistArchetypeV1,
    SquadBlueprintV1,
    SquadMemberV1,
)
from fractalpus.specialization.negative_ledger import (
    DEFAULT_NEGATIVE_LEDGER_REL,
    NEGATIVE_LEDGER_SCHEMA_VERSION,
    NegativeLedgerEntryV1,
    append_placebo_demotion,
    load_negative_ledger,
    verify_negative_ledger_entry,
)
from fractalpus.specialization.overlays import (
    discover_repo_domains,
    resolve_auto_overlay,
)
from fractalpus.specialization.policy import (
    _discover_config_layers,
    is_model_or_tier_banned,
    load_banned_models_from_config,
)
from fractalpus.specialization.selector import (
    _resolve_jev_scorer,
    select_specialist,
)
from fractalpus.specialization.squads import (
    evolve_and_select_squad,
    inject_squad_into_manifest,
)
from fractalpus.specialization.store import (
    SpecializationStore,
    _recompute_scorecard,
    validate_attributed_role_outcome,
)
from fractalpus.specialization.worktree_store import resolve_shared_specialization_dir

__all__ = [
    "AutoOverlayResolutionV1",
    "BAIEliminationReceiptV1",
    "BUILTIN_SPECIALIST_ARCHETYPES",
    "BanditArmStateV1",
    "CORE_WORKFLOW_ROLES",
    "ColdStartPrior",
    "ContextualSpecializationBandit",
    "DEFAULT_ABSTAIN_THRESHOLD",
    "DEFAULT_BASELINE_COST_USD",
    "DEFAULT_LOW_RELIABILITY_THRESHOLD",
    "DEFAULT_NEGATIVE_LEDGER_REL",
    "DEFAULT_PILOT_RECEIPT_REL",
    "DEFAULT_SEEDED_FLAW_CASES",
    "DEFAULT_STORE_DIR",
    "JEV_HOSTED_MODEL_ID",
    "JEV_HOSTED_PROFILE",
    "JEV_INPUT_USD_PER_1M_TOKENS",
    "JEV_INPUT_USD_PER_TOKEN",
    "JEV_OUTPUT_USD_PER_1M_TOKENS",
    "JEV_OUTPUT_USD_PER_TOKEN",
    "JEV_PRICING_PROFILE_NAME",
    "JEV_TEXT_LATENCY_P50_MS",
    "JEV_VISION_LATENCY_P50_MS",
    "JEV_VISION_LATENCY_P95_MS",
    "LOW_PERSONA_SENSITIVITY_WARNING",
    "LeakageError",
    "MAX_RATIONALE_CHARS",
    "NEGATIVE_LEDGER_SCHEMA_VERSION",
    "NegativeLedgerEntryV1",
    "NormalMixtureBAIRacer",
    "ORACLE_SCHEMA_VERSION",
    "PILOT_SCHEMA_VERSION",
    "PersonaArmSpec",
    "RankedSpecializationComboV1",
    "RoleOutcomeEventV1",
    "RoleScorecardV1",
    "SelectionCandidateV1",
    "SelectionReceiptV1",
    "SeededFlawCase",
    "SpecialistArchetypeV1",
    "SpecializationStore",
    "SquadBlueprintV1",
    "SquadMemberV1",
    "VALID_COST_PROVENANCES",
    "VALID_SQUAD_STATES",
    "VALID_SQUAD_TOPOLOGIES",
    "append_placebo_demotion",
    "compose_archetype_overlay",
    "compute_brier_score",
    "compute_dylan_importance",
    "compute_ece_10bin",
    "compute_table2_reliability",
    "default_cold_start_priors",
    "default_four_arms",
    "discover_repo_domains",
    "ensure_placebo_arm",
    "estimate_jev_hosted_cost_usd",
    "evolve_and_select_squad",
    "evolve_store_live",
    "get_builtin_archetype",
    "infer_task_family",
    "inject_squad_into_manifest",
    "is_model_or_tier_banned",
    "list_builtin_archetypes",
    "load_banned_models_from_config",
    "load_negative_ledger",
    "normalize_task_family",
    "partition_files_into_disjoint_globs",
    "probe_repo_stack",
    "rank_role_overlay_tier_combos",
    "resolve_auto_overlay",
    "resolve_shared_specialization_dir",
    "run_persona_oracle_probe",
    "run_table2_persona_sensitivity_pilot",
    "score_candidates_with_hosted_jev",
    "select_specialist",
    "stratified_persona_pairs",
    "validate_all_registered_squads",
    "validate_attributed_role_outcome",
    "validate_squad_blueprint_disjointness",
    "verify_negative_ledger_entry",
    "wilson_ci_95",
]
