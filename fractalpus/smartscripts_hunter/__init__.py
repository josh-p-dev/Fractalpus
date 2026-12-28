"""Autonomic SmartScript Hunter, In-The-Moment Composition Reflex, and Jev 1.16 Tuner."""

from fractalpus.smartscripts_hunter.airgap import (
    DEFAULT_EXCLUDE_PATTERNS,
    ensure_git_info_exclude,
    is_within_repo,
    safe_write_json,
    scrub_secrets,
    scrub_structure,
)
from fractalpus.smartscripts_hunter.composition_reflex import (
    ReflexDecision,
    ToolEvent,
    build_hybrid_smartscript_v2,
    compute_amortization_voi,
    evaluate_window,
    record_gravity_well_response,
)
from fractalpus.smartscripts_hunter.hunter import (
    HuntScanReport,
    WorkflowCluster,
    scan_repo,
    synthesize_from_scan,
)
from fractalpus.smartscripts_hunter.jev_tuner import (
    LabeledOutcome,
    PerturbationCase,
    calibrate_threshold,
    check_choice_permutation_stability,
    check_perturbation_sensitivity,
    rollback_node,
    tune_node,
)
from fractalpus.smartscripts_hunter.registry import (
    ComposableRegistry,
    ComposableTool,
    RegistryValidationError,
    validate_no_invented_caps,
)

__all__ = [
    "ComposableRegistry",
    "ComposableTool",
    "DEFAULT_EXCLUDE_PATTERNS",
    "HuntScanReport",
    "LabeledOutcome",
    "PerturbationCase",
    "ReflexDecision",
    "RegistryValidationError",
    "ToolEvent",
    "WorkflowCluster",
    "build_hybrid_smartscript_v2",
    "calibrate_threshold",
    "check_choice_permutation_stability",
    "check_perturbation_sensitivity",
    "compute_amortization_voi",
    "ensure_git_info_exclude",
    "evaluate_window",
    "is_within_repo",
    "record_gravity_well_response",
    "rollback_node",
    "safe_write_json",
    "scan_repo",
    "scrub_secrets",
    "scrub_structure",
    "synthesize_from_scan",
    "tune_node",
    "validate_no_invented_caps",
]
