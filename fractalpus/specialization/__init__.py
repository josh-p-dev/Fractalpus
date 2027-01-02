"""Fractalpus emergent specialization and squad synthesis package."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "LeakageError": ("fractalpus.topology_ledger", "LeakageError"),
    # _helpers
    "_globs_overlap": ("fractalpus.specialization._helpers", "_globs_overlap"),
    "_local_fit_score": ("fractalpus.specialization._helpers", "_local_fit_score"),
    "_verify_disjoint_globs": ("fractalpus.specialization._helpers", "_verify_disjoint_globs"),
    "normalize_task_family": ("fractalpus.specialization._helpers", "normalize_task_family"),
    "partition_files_into_disjoint_globs": ("fractalpus.specialization._helpers", "partition_files_into_disjoint_globs"),
    "validate_all_registered_squads": ("fractalpus.specialization._helpers", "validate_all_registered_squads"),
    "validate_squad_blueprint_disjointness": ("fractalpus.specialization._helpers", "validate_squad_blueprint_disjointness"),
    # _storage
    "_STORAGE_LOCKS": ("fractalpus.specialization._storage", "_STORAGE_LOCKS"),
    "_locked_append_jsonl": ("fractalpus.specialization._storage", "_locked_append_jsonl"),
    "_locked_read_jsonl": ("fractalpus.specialization._storage", "_locked_read_jsonl"),
    "_locked_rewrite_jsonl": ("fractalpus.specialization._storage", "_locked_rewrite_jsonl"),
    "_storage_file_lock": ("fractalpus.specialization._storage", "_storage_file_lock"),
    "_strict_locked_read_jsonl": ("fractalpus.specialization._storage", "_strict_locked_read_jsonl"),
    # archetypes
    "BUILTIN_SPECIALIST_ARCHETYPES": ("fractalpus.specialization.archetypes", "BUILTIN_SPECIALIST_ARCHETYPES"),
    "_BUILTIN_ARCHETYPE_MAP": ("fractalpus.specialization.archetypes", "_BUILTIN_ARCHETYPE_MAP"),
    "compose_archetype_overlay": ("fractalpus.specialization.archetypes", "compose_archetype_overlay"),
    "get_builtin_archetype": ("fractalpus.specialization.archetypes", "get_builtin_archetype"),
    "list_builtin_archetypes": ("fractalpus.specialization.archetypes", "list_builtin_archetypes"),
    # auto_evolver
    "evolve_store_live": ("fractalpus.specialization.auto_evolver", "evolve_store_live"),
    # bai_racing
    "BAIEliminationReceiptV1": ("fractalpus.specialization.bai_racing", "BAIEliminationReceiptV1"),
    "NormalMixtureBAIRacer": ("fractalpus.specialization.bai_racing", "NormalMixtureBAIRacer"),
    "ensure_placebo_arm": ("fractalpus.specialization.bai_racing", "ensure_placebo_arm"),
    # bandit
    "ContextualSpecializationBandit": ("fractalpus.specialization.bandit", "ContextualSpecializationBandit"),
    "default_cold_start_priors": ("fractalpus.specialization.bandit", "default_cold_start_priors"),
    "rank_role_overlay_tier_combos": ("fractalpus.specialization.bandit", "rank_role_overlay_tier_combos"),
    # calibration
    "compute_brier_score": ("fractalpus.specialization.calibration", "compute_brier_score"),
    "compute_dylan_importance": ("fractalpus.specialization.calibration", "compute_dylan_importance"),
    "compute_ece_10bin": ("fractalpus.specialization.calibration", "compute_ece_10bin"),
    "wilson_ci_95": ("fractalpus.specialization.calibration", "wilson_ci_95"),
    # constants
    "CORE_WORKFLOW_ROLES": ("fractalpus.specialization.constants", "CORE_WORKFLOW_ROLES"),
    "DEFAULT_ABSTAIN_THRESHOLD": ("fractalpus.specialization.constants", "DEFAULT_ABSTAIN_THRESHOLD"),
    "DEFAULT_BASELINE_COST_USD": ("fractalpus.specialization.constants", "DEFAULT_BASELINE_COST_USD"),
    "DEFAULT_STORE_DIR": ("fractalpus.specialization.constants", "DEFAULT_STORE_DIR"),
    "JEV_HOSTED_MODEL_ID": ("fractalpus.specialization.constants", "JEV_HOSTED_MODEL_ID"),
    "JEV_HOSTED_PROFILE": ("fractalpus.specialization.constants", "JEV_HOSTED_PROFILE"),
    "JEV_INPUT_USD_PER_1M_TOKENS": ("fractalpus.specialization.constants", "JEV_INPUT_USD_PER_1M_TOKENS"),
    "JEV_INPUT_USD_PER_TOKEN": ("fractalpus.specialization.constants", "JEV_INPUT_USD_PER_TOKEN"),
    "JEV_OUTPUT_USD_PER_1M_TOKENS": ("fractalpus.specialization.constants", "JEV_OUTPUT_USD_PER_1M_TOKENS"),
    "JEV_OUTPUT_USD_PER_TOKEN": ("fractalpus.specialization.constants", "JEV_OUTPUT_USD_PER_TOKEN"),
    "JEV_PRICING_PROFILE_NAME": ("fractalpus.specialization.constants", "JEV_PRICING_PROFILE_NAME"),
    "JEV_TEXT_LATENCY_P50_MS": ("fractalpus.specialization.constants", "JEV_TEXT_LATENCY_P50_MS"),
    "JEV_VISION_LATENCY_P50_MS": ("fractalpus.specialization.constants", "JEV_VISION_LATENCY_P50_MS"),
    "JEV_VISION_LATENCY_P95_MS": ("fractalpus.specialization.constants", "JEV_VISION_LATENCY_P95_MS"),
    "MAX_RATIONALE_CHARS": ("fractalpus.specialization.constants", "MAX_RATIONALE_CHARS"),
    "VALID_COST_PROVENANCES": ("fractalpus.specialization.constants", "VALID_COST_PROVENANCES"),
    "VALID_SQUAD_STATES": ("fractalpus.specialization.constants", "VALID_SQUAD_STATES"),
    "VALID_SQUAD_TOPOLOGIES": ("fractalpus.specialization.constants", "VALID_SQUAD_TOPOLOGIES"),
    "_DEFAULT_CHILD_ONLY_BANNED": ("fractalpus.specialization.constants", "_DEFAULT_CHILD_ONLY_BANNED"),
    "_DEFAULT_TIER_MODELS": ("fractalpus.specialization.constants", "_DEFAULT_TIER_MODELS"),
    "_DEFAULT_UNIVERSAL_BANNED": ("fractalpus.specialization.constants", "_DEFAULT_UNIVERSAL_BANNED"),
    "_HARD_MAX_OVERLAY_CHARS": ("fractalpus.specialization.constants", "_HARD_MAX_OVERLAY_CHARS"),
    "_MIN_OVERLAY_CHARS": ("fractalpus.specialization.constants", "_MIN_OVERLAY_CHARS"),
    "estimate_jev_hosted_cost_usd": ("fractalpus.specialization.constants", "estimate_jev_hosted_cost_usd"),
    # domain_synthesis
    "infer_task_family": ("fractalpus.specialization.domain_synthesis", "infer_task_family"),
    "probe_repo_stack": ("fractalpus.specialization.domain_synthesis", "probe_repo_stack"),
    # firewall
    "_check_overlay_boundary_firewall": ("fractalpus.specialization.firewall", "_check_overlay_boundary_firewall"),
    # jev_scorer
    "score_candidates_with_hosted_jev": ("fractalpus.specialization.jev_scorer", "score_candidates_with_hosted_jev"),
    # live_persona_oracle
    "DEFAULT_LOW_RELIABILITY_THRESHOLD": ("fractalpus.specialization.live_persona_oracle", "DEFAULT_LOW_RELIABILITY_THRESHOLD"),
    "DEFAULT_PILOT_RECEIPT_REL": ("fractalpus.specialization.live_persona_oracle", "DEFAULT_PILOT_RECEIPT_REL"),
    "DEFAULT_SEEDED_FLAW_CASES": ("fractalpus.specialization.live_persona_oracle", "DEFAULT_SEEDED_FLAW_CASES"),
    "LOW_PERSONA_SENSITIVITY_WARNING": ("fractalpus.specialization.live_persona_oracle", "LOW_PERSONA_SENSITIVITY_WARNING"),
    "ORACLE_SCHEMA_VERSION": ("fractalpus.specialization.live_persona_oracle", "ORACLE_SCHEMA_VERSION"),
    "PILOT_SCHEMA_VERSION": ("fractalpus.specialization.live_persona_oracle", "PILOT_SCHEMA_VERSION"),
    "PersonaArmSpec": ("fractalpus.specialization.live_persona_oracle", "PersonaArmSpec"),
    "SeededFlawCase": ("fractalpus.specialization.live_persona_oracle", "SeededFlawCase"),
    "compute_table2_reliability": ("fractalpus.specialization.live_persona_oracle", "compute_table2_reliability"),
    "default_four_arms": ("fractalpus.specialization.live_persona_oracle", "default_four_arms"),
    "run_persona_oracle_probe": ("fractalpus.specialization.live_persona_oracle", "run_persona_oracle_probe"),
    "run_table2_persona_sensitivity_pilot": ("fractalpus.specialization.live_persona_oracle", "run_table2_persona_sensitivity_pilot"),
    "stratified_persona_pairs": ("fractalpus.specialization.live_persona_oracle", "stratified_persona_pairs"),
    # models
    "AutoOverlayResolutionV1": ("fractalpus.specialization.models", "AutoOverlayResolutionV1"),
    "BanditArmStateV1": ("fractalpus.specialization.models", "BanditArmStateV1"),
    "ColdStartPrior": ("fractalpus.specialization.models", "ColdStartPrior"),
    "RankedSpecializationComboV1": ("fractalpus.specialization.models", "RankedSpecializationComboV1"),
    "RoleOutcomeEventV1": ("fractalpus.specialization.models", "RoleOutcomeEventV1"),
    "RoleScorecardV1": ("fractalpus.specialization.models", "RoleScorecardV1"),
    "SelectionCandidateV1": ("fractalpus.specialization.models", "SelectionCandidateV1"),
    "SelectionReceiptV1": ("fractalpus.specialization.models", "SelectionReceiptV1"),
    "SpecialistArchetypeV1": ("fractalpus.specialization.models", "SpecialistArchetypeV1"),
    "SquadBlueprintV1": ("fractalpus.specialization.models", "SquadBlueprintV1"),
    "SquadMemberV1": ("fractalpus.specialization.models", "SquadMemberV1"),
    # negative_ledger
    "DEFAULT_NEGATIVE_LEDGER_REL": ("fractalpus.specialization.negative_ledger", "DEFAULT_NEGATIVE_LEDGER_REL"),
    "NEGATIVE_LEDGER_SCHEMA_VERSION": ("fractalpus.specialization.negative_ledger", "NEGATIVE_LEDGER_SCHEMA_VERSION"),
    "NegativeLedgerEntryV1": ("fractalpus.specialization.negative_ledger", "NegativeLedgerEntryV1"),
    "append_placebo_demotion": ("fractalpus.specialization.negative_ledger", "append_placebo_demotion"),
    "load_negative_ledger": ("fractalpus.specialization.negative_ledger", "load_negative_ledger"),
    "verify_negative_ledger_entry": ("fractalpus.specialization.negative_ledger", "verify_negative_ledger_entry"),
    # overlays
    "discover_repo_domains": ("fractalpus.specialization.overlays", "discover_repo_domains"),
    "resolve_auto_overlay": ("fractalpus.specialization.overlays", "resolve_auto_overlay"),
    # policy
    "_discover_config_layers": ("fractalpus.specialization.policy", "_discover_config_layers"),
    "is_model_or_tier_banned": ("fractalpus.specialization.policy", "is_model_or_tier_banned"),
    "load_banned_models_from_config": ("fractalpus.specialization.policy", "load_banned_models_from_config"),
    # selector
    "_resolve_jev_scorer": ("fractalpus.specialization.selector", "_resolve_jev_scorer"),
    "select_specialist": ("fractalpus.specialization.selector", "select_specialist"),
    # squads
    "evolve_and_select_squad": ("fractalpus.specialization.squads", "evolve_and_select_squad"),
    "inject_squad_into_manifest": ("fractalpus.specialization.squads", "inject_squad_into_manifest"),
    # store
    "SpecializationStore": ("fractalpus.specialization.store", "SpecializationStore"),
    "_recompute_scorecard": ("fractalpus.specialization.store", "_recompute_scorecard"),
    "validate_attributed_role_outcome": ("fractalpus.specialization.store", "validate_attributed_role_outcome"),
    # worktree_store
    "resolve_shared_specialization_dir": ("fractalpus.specialization.worktree_store", "resolve_shared_specialization_dir"),
}


def _load_selector() -> Any:
    import fractalpus.specialization.selector as _mod

    return _mod


_STATIC_MODULE_LOADERS: dict[str, Any] = {
    "fractalpus.specialization.selector": _load_selector,
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        module_path, attr_name = target
        loader = _STATIC_MODULE_LOADERS.get(module_path)
        module = loader() if loader is not None else importlib.import_module(module_path)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


__all__ = [
    "BUILTIN_SPECIALIST_ARCHETYPES",
    "CORE_WORKFLOW_ROLES",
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
    "MAX_RATIONALE_CHARS",
    "NEGATIVE_LEDGER_SCHEMA_VERSION",
    "ORACLE_SCHEMA_VERSION",
    "PILOT_SCHEMA_VERSION",
    "VALID_COST_PROVENANCES",
    "VALID_SQUAD_STATES",
    "VALID_SQUAD_TOPOLOGIES",
    "AutoOverlayResolutionV1",
    "BAIEliminationReceiptV1",
    "BanditArmStateV1",
    "ColdStartPrior",
    "ContextualSpecializationBandit",
    "LeakageError",
    "NegativeLedgerEntryV1",
    "NormalMixtureBAIRacer",
    "PersonaArmSpec",
    "RankedSpecializationComboV1",
    "RoleOutcomeEventV1",
    "RoleScorecardV1",
    "SeededFlawCase",
    "SelectionCandidateV1",
    "SelectionReceiptV1",
    "SpecialistArchetypeV1",
    "SpecializationStore",
    "SquadBlueprintV1",
    "SquadMemberV1",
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
