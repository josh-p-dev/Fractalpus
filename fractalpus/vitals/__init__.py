"""Modular organizational vitals and anti-dormancy package (split from scripts/org_vitals.py)."""

from __future__ import annotations

from fractalpus.vitals.checks_hygiene import (
    check_compounding_hooks_unwired,
    check_plugin_version_drift,
    check_registry_worktree_hygiene,
)
from fractalpus.vitals.checks_topology import check_topology_parallelism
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
from fractalpus.vitals.degraded_organ_reconciler import (
    DegradedOrganReconcileResult,
    reconcile_degraded_organs,
)
from fractalpus.vitals.degraded_organs_drilldown import (
    DRILLDOWN_SCHEMA_VERSION,
    DegradedOrganDiagnostic,
    collect_degraded_organs_drilldown,
    format_degraded_organs_json,
    format_degraded_organs_plain,
)
from fractalpus.vitals.foom_receipt_compiler import (
    DEFAULT_FOOM_HTML_FILENAME,
    DEFAULT_FOOM_MD_FILENAME,
    DEFAULT_FOOM_THRESHOLDS,
    FOOM_RECEIPT_SCHEMA_VERSION,
    compile_foom_receipt,
    evaluate_foom_thresholds,
    render_foom_receipt_markdown,
    render_foom_scorecard_html,
)
from fractalpus.vitals.friction_radar import run_friction_radar
from fractalpus.vitals.observer import (
    dedup_done_audit_receipts,
    reconcile_observer_events,
    record_eligible_event,
    record_witnessed_event,
)
from fractalpus.vitals.pqc_slo_telemetry_exporter import (
    SLO_BUNDLE_SCHEMA_VERSION,
    LatencyHistogram,
    SignedSloTelemetryBundle,
    SloBundleVerificationResult,
    collect_slo_metrics,
    compute_latency_histogram,
    export_signed_slo_bundle,
    redact_bucket_a,
    verify_slo_bundle,
)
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
from fractalpus.vitals.scoreboard_publisher import (
    DEFAULT_SCOREBOARD_FILENAME,
    SCOREBOARD_SCHEMA_VERSION,
    UNMEASURED,
    collect_scoreboard_metrics,
    publish_scoreboard,
    render_scoreboard_markdown,
)

_WAVE_VERIFIER_LAZY_EXPORTS: dict[str, str] = {
    "WAVE_VERIFIER_DISPATCH_SCHEMA_VERSION": "SCHEMA_VERSION",
    "VerifierReceipt": "VerifierReceipt",
    "VerifierSpec": "VerifierSpec",
    "WaveVerifierBatchReceipt": "WaveVerifierBatchReceipt",
    "build_default_wave_verifier_registry": "build_default_wave_verifier_registry",
    "dispatch_wave_verifiers": "dispatch_wave_verifiers",
}


def __getattr__(name: str) -> object:
    target_name = _WAVE_VERIFIER_LAZY_EXPORTS.get(name)
    if target_name is not None:
        from fractalpus.vitals import wave_verifier_live_dispatch

        value = getattr(wave_verifier_live_dispatch, target_name)
        globals()[name] = value
        return value
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)

__all__ = [
    "ALARM_REMEDIATION_HINTS",
    "BOARD_AUDIT_CACHE_RELPATH",
    "BOARD_AUDIT_CACHE_SCHEMA",
    "CANONICAL_JEV_LABELS",
    "DEFAULT_FOOM_HTML_FILENAME",
    "DEFAULT_FOOM_MD_FILENAME",
    "DEFAULT_FOOM_THRESHOLDS",
    "DEFAULT_SCOREBOARD_FILENAME",
    "DRILLDOWN_SCHEMA_VERSION",
    "FOOM_RECEIPT_SCHEMA_VERSION",
    "FRACTALPUS_PKG_DIR",
    "HEALTH_STATES",
    "HIGH_EFFORT_GEARS",
    "HUMAN_INTERVENTION_LEDGER",
    "JEV_OUTCOMES_FILENAME",
    "JEV_THRESHOLDS_FILENAME",
    "KNOWN_LIVE_HOOK_KEYS",
    "OBSERVER_RECOVERY_CONSECUTIVE_WITNESSED",
    "REPO_ROOT",
    "SCOREBOARD_SCHEMA_VERSION",
    "SCRIPTS_DIR",
    "SEMVER_3_0_0",
    "SLO_BUNDLE_SCHEMA_VERSION",
    "TERMINAL_WITNESS_STAGES",
    "UNMEASURED",
    "WAVE_VERIFIER_DISPATCH_SCHEMA_VERSION",
    "DegradedOrganDiagnostic",
    "DegradedOrganReconcileResult",
    "LatencyHistogram",
    "SignedSloTelemetryBundle",
    "SloBundleVerificationResult",
    "VerifierReceipt",
    "VerifierSpec",
    "WaveVerifierBatchReceipt",
    "build_default_wave_verifier_registry",
    "check_board_drift",
    "check_compounding_hooks_unwired",
    "check_plugin_version_drift",
    "check_registry_worktree_hygiene",
    "check_topology_parallelism",
    "collect_degraded_organs_drilldown",
    "collect_scoreboard_metrics",
    "collect_slo_metrics",
    "compile_foom_receipt",
    "compute_baseline_diff",
    "compute_latency_histogram",
    "dedup_done_audit_receipts",
    "dispatch_wave_verifiers",
    "emit_summary",
    "evaluate_foom_thresholds",
    "export_signed_slo_bundle",
    "filter_report_warnings",
    "format_baseline_diff",
    "format_degraded_organs_json",
    "format_degraded_organs_plain",
    "format_vitals_banner",
    "format_vitals_json_summary",
    "format_vitals_markdown",
    "format_vitals_oneline",
    "format_vitals_table",
    "get_remediation_hint",
    "load_raw_jev_overlay",
    "publish_scoreboard",
    "reconcile_degraded_organs",
    "reconcile_observer_events",
    "record_eligible_event",
    "record_witnessed_event",
    "redact_bucket_a",
    "render_foom_receipt_markdown",
    "render_foom_scorecard_html",
    "render_scoreboard_markdown",
    "run_friction_radar",
    "run_vitals",
    "verify_slo_bundle",
]
