"""Modular organizational vitals and anti-dormancy package (split from scripts/org_vitals.py)."""

from __future__ import annotations

from fractalpus.vitals.common import (
    ALARM_REMEDIATION_HINTS,
    BOARD_AUDIT_CACHE_RELPATH,
    BOARD_AUDIT_CACHE_SCHEMA,
    CANONICAL_JEV_LABELS,
    FRACTALPUS_PKG_DIR,
    HEALTH_STATES,
    HIGH_EFFORT_GEARS,
    HUMAN_INTERVENTION_LEDGER,
    JEV_OUTCOMES_FILENAME,
    JEV_THRESHOLDS_FILENAME,
    KNOWN_LIVE_HOOK_KEYS,
    OBSERVER_RECOVERY_CONSECUTIVE_WITNESSED,
    REPO_ROOT,
    SCRIPTS_DIR,
    SEMVER_3_0_0,
    TERMINAL_WITNESS_STAGES,
    emit_summary,
    get_remediation_hint,
    load_raw_jev_overlay,
)
from fractalpus.vitals.observer import (
    dedup_done_audit_receipts,
    reconcile_observer_events,
    record_eligible_event,
    record_witnessed_event,
)
from fractalpus.vitals.checks_topology import check_topology_parallelism
from fractalpus.vitals.checks_hygiene import (
    check_compounding_hooks_unwired,
    check_plugin_version_drift,
    check_registry_worktree_hygiene,
)
from fractalpus.vitals.friction_radar import run_friction_radar
from fractalpus.vitals.reporting import (
    check_board_drift,
    compute_baseline_diff,
    filter_report_warnings,
    format_baseline_diff,
    format_vitals_banner,
    format_vitals_json_summary,
    format_vitals_markdown,
    format_vitals_oneline,
    format_vitals_table,
)
from fractalpus.vitals.runner import run_vitals

__all__ = [
    "ALARM_REMEDIATION_HINTS",
    "BOARD_AUDIT_CACHE_RELPATH",
    "BOARD_AUDIT_CACHE_SCHEMA",
    "CANONICAL_JEV_LABELS",
    "FRACTALPUS_PKG_DIR",
    "HEALTH_STATES",
    "HIGH_EFFORT_GEARS",
    "HUMAN_INTERVENTION_LEDGER",
    "JEV_OUTCOMES_FILENAME",
    "JEV_THRESHOLDS_FILENAME",
    "KNOWN_LIVE_HOOK_KEYS",
    "OBSERVER_RECOVERY_CONSECUTIVE_WITNESSED",
    "REPO_ROOT",
    "SCRIPTS_DIR",
    "SEMVER_3_0_0",
    "TERMINAL_WITNESS_STAGES",
    "check_board_drift",
    "check_compounding_hooks_unwired",
    "check_plugin_version_drift",
    "check_registry_worktree_hygiene",
    "check_topology_parallelism",
    "compute_baseline_diff",
    "dedup_done_audit_receipts",
    "emit_summary",
    "filter_report_warnings",
    "format_baseline_diff",
    "format_vitals_banner",
    "format_vitals_json_summary",
    "format_vitals_markdown",
    "format_vitals_oneline",
    "format_vitals_table",
    "get_remediation_hint",
    "load_raw_jev_overlay",
    "reconcile_observer_events",
    "record_eligible_event",
    "record_witnessed_event",
    "run_friction_radar",
    "run_vitals",
]
