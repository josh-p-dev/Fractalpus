"""Autonomous CI self-healing and SmartScript crystallization package."""

from __future__ import annotations

from fractalpus.ci.autonomous_ci_healer import (
    CAUSE_FAMILIES,
    DEFAULT_CRYSTALLIZED_PREFIX,
    DEFAULT_HEAL_HISTORY_REL,
    DEFAULT_PENDING_CI_RECEIPTS_REL,
    PROVENANCE_DRY_RUN,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    SCHEMA_VERSION,
    SMARTSCRIPT_SCHEMA_VERSION,
    CIFailureClassification,
    CISelfHealTickReport,
    CrystallizationResult,
    FastGateResult,
    classify_ci_failure,
    crystallize_ci_repair_smartscript,
    discover_crystallized_ci_smartscripts,
    run_ci_self_heal_tick,
    run_fast_gate_precheck,
    validate_repair_safety,
)

__all__ = [
    "CAUSE_FAMILIES",
    "DEFAULT_CRYSTALLIZED_PREFIX",
    "DEFAULT_HEAL_HISTORY_REL",
    "DEFAULT_PENDING_CI_RECEIPTS_REL",
    "PROVENANCE_DRY_RUN",
    "PROVENANCE_LIVE",
    "PROVENANCE_SYNTHETIC",
    "SCHEMA_VERSION",
    "SMARTSCRIPT_SCHEMA_VERSION",
    "CIFailureClassification",
    "CISelfHealTickReport",
    "CrystallizationResult",
    "FastGateResult",
    "classify_ci_failure",
    "crystallize_ci_repair_smartscript",
    "discover_crystallized_ci_smartscripts",
    "run_ci_self_heal_tick",
    "run_fast_gate_precheck",
    "validate_repair_safety",
]
