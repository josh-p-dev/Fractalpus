"""Modular organizational vitals and anti-dormancy package (split from scripts/org_vitals.py)."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # checks_hygiene
    "check_compounding_hooks_unwired": ("fractalpus.vitals.checks_hygiene", "check_compounding_hooks_unwired"),
    "check_plugin_version_drift": ("fractalpus.vitals.checks_hygiene", "check_plugin_version_drift"),
    "check_registry_worktree_hygiene": ("fractalpus.vitals.checks_hygiene", "check_registry_worktree_hygiene"),
    # checks_topology
    "check_topology_parallelism": ("fractalpus.vitals.checks_topology", "check_topology_parallelism"),
    # common
    "ALARM_REMEDIATION_HINTS": ("fractalpus.vitals.common", "ALARM_REMEDIATION_HINTS"),
    "BOARD_AUDIT_CACHE_RELPATH": ("fractalpus.vitals.common", "BOARD_AUDIT_CACHE_RELPATH"),
    "BOARD_AUDIT_CACHE_SCHEMA": ("fractalpus.vitals.common", "BOARD_AUDIT_CACHE_SCHEMA"),
    "CANONICAL_JEV_LABELS": ("fractalpus.vitals.common", "CANONICAL_JEV_LABELS"),
    "FRACTALPUS_PKG_DIR": ("fractalpus.vitals.common", "FRACTALPUS_PKG_DIR"),
    "HEALTH_STATES": ("fractalpus.vitals.common", "HEALTH_STATES"),
    "HIGH_EFFORT_GEARS": ("fractalpus.vitals.common", "HIGH_EFFORT_GEARS"),
    "HUMAN_INTERVENTION_LEDGER": ("fractalpus.vitals.common", "HUMAN_INTERVENTION_LEDGER"),
    "JEV_OUTCOMES_FILENAME": ("fractalpus.vitals.common", "JEV_OUTCOMES_FILENAME"),
    "JEV_THRESHOLDS_FILENAME": ("fractalpus.vitals.common", "JEV_THRESHOLDS_FILENAME"),
    "KNOWN_LIVE_HOOK_KEYS": ("fractalpus.vitals.common", "KNOWN_LIVE_HOOK_KEYS"),
    "OBSERVER_RECOVERY_CONSECUTIVE_WITNESSED": ("fractalpus.vitals.common", "OBSERVER_RECOVERY_CONSECUTIVE_WITNESSED"),
    "REPO_ROOT": ("fractalpus.vitals.common", "REPO_ROOT"),
    "SCRIPTS_DIR": ("fractalpus.vitals.common", "SCRIPTS_DIR"),
    "SEMVER_3_0_0": ("fractalpus.vitals.common", "SEMVER_3_0_0"),
    "TERMINAL_WITNESS_STAGES": ("fractalpus.vitals.common", "TERMINAL_WITNESS_STAGES"),
    "emit_summary": ("fractalpus.vitals.common", "emit_summary"),
    "get_remediation_hint": ("fractalpus.vitals.common", "get_remediation_hint"),
    "load_raw_jev_overlay": ("fractalpus.vitals.common", "load_raw_jev_overlay"),
    # degraded_organ_reconciler
    "DegradedOrganReconcileResult": ("fractalpus.vitals.degraded_organ_reconciler", "DegradedOrganReconcileResult"),
    "reconcile_degraded_organs": ("fractalpus.vitals.degraded_organ_reconciler", "reconcile_degraded_organs"),
    # degraded_organs_drilldown
    "DRILLDOWN_SCHEMA_VERSION": ("fractalpus.vitals.degraded_organs_drilldown", "DRILLDOWN_SCHEMA_VERSION"),
    "DegradedOrganDiagnostic": ("fractalpus.vitals.degraded_organs_drilldown", "DegradedOrganDiagnostic"),
    "collect_degraded_organs_drilldown": ("fractalpus.vitals.degraded_organs_drilldown", "collect_degraded_organs_drilldown"),
    "format_degraded_organs_json": ("fractalpus.vitals.degraded_organs_drilldown", "format_degraded_organs_json"),
    "format_degraded_organs_plain": ("fractalpus.vitals.degraded_organs_drilldown", "format_degraded_organs_plain"),
    # foom_receipt_compiler
    "DEFAULT_FOOM_HTML_FILENAME": ("fractalpus.vitals.foom_receipt_compiler", "DEFAULT_FOOM_HTML_FILENAME"),
    "DEFAULT_FOOM_MD_FILENAME": ("fractalpus.vitals.foom_receipt_compiler", "DEFAULT_FOOM_MD_FILENAME"),
    "DEFAULT_FOOM_THRESHOLDS": ("fractalpus.vitals.foom_receipt_compiler", "DEFAULT_FOOM_THRESHOLDS"),
    "FOOM_RECEIPT_SCHEMA_VERSION": ("fractalpus.vitals.foom_receipt_compiler", "FOOM_RECEIPT_SCHEMA_VERSION"),
    "compile_foom_receipt": ("fractalpus.vitals.foom_receipt_compiler", "compile_foom_receipt"),
    "evaluate_foom_thresholds": ("fractalpus.vitals.foom_receipt_compiler", "evaluate_foom_thresholds"),
    "render_foom_receipt_markdown": ("fractalpus.vitals.foom_receipt_compiler", "render_foom_receipt_markdown"),
    "render_foom_scorecard_html": ("fractalpus.vitals.foom_receipt_compiler", "render_foom_scorecard_html"),
    # friction_radar
    "run_friction_radar": ("fractalpus.vitals.friction_radar", "run_friction_radar"),
    # observer
    "dedup_done_audit_receipts": ("fractalpus.vitals.observer", "dedup_done_audit_receipts"),
    "reconcile_observer_events": ("fractalpus.vitals.observer", "reconcile_observer_events"),
    "record_eligible_event": ("fractalpus.vitals.observer", "record_eligible_event"),
    "record_witnessed_event": ("fractalpus.vitals.observer", "record_witnessed_event"),
    # pqc_slo_telemetry_exporter
    "SLO_BUNDLE_SCHEMA_VERSION": ("fractalpus.vitals.pqc_slo_telemetry_exporter", "SLO_BUNDLE_SCHEMA_VERSION"),
    "LatencyHistogram": ("fractalpus.vitals.pqc_slo_telemetry_exporter", "LatencyHistogram"),
    "SignedSloTelemetryBundle": ("fractalpus.vitals.pqc_slo_telemetry_exporter", "SignedSloTelemetryBundle"),
    "SloBundleVerificationResult": ("fractalpus.vitals.pqc_slo_telemetry_exporter", "SloBundleVerificationResult"),
    "collect_slo_metrics": ("fractalpus.vitals.pqc_slo_telemetry_exporter", "collect_slo_metrics"),
    "compute_latency_histogram": ("fractalpus.vitals.pqc_slo_telemetry_exporter", "compute_latency_histogram"),
    "export_signed_slo_bundle": ("fractalpus.vitals.pqc_slo_telemetry_exporter", "export_signed_slo_bundle"),
    "redact_bucket_a": ("fractalpus.vitals.pqc_slo_telemetry_exporter", "redact_bucket_a"),
    "verify_slo_bundle": ("fractalpus.vitals.pqc_slo_telemetry_exporter", "verify_slo_bundle"),
    # reporting
    "check_board_drift": ("fractalpus.vitals.reporting", "check_board_drift"),
    "compute_baseline_diff": ("fractalpus.vitals.reporting", "compute_baseline_diff"),
    "filter_report_warnings": ("fractalpus.vitals.reporting", "filter_report_warnings"),
    "format_baseline_diff": ("fractalpus.vitals.reporting", "format_baseline_diff"),
    "format_vitals_banner": ("fractalpus.vitals.reporting", "format_vitals_banner"),
    "format_vitals_json_summary": ("fractalpus.vitals.reporting", "format_vitals_json_summary"),
    "format_vitals_markdown": ("fractalpus.vitals.reporting", "format_vitals_markdown"),
    "format_vitals_oneline": ("fractalpus.vitals.reporting", "format_vitals_oneline"),
    "format_vitals_table": ("fractalpus.vitals.reporting", "format_vitals_table"),
    # runner
    "run_vitals": ("fractalpus.vitals.runner", "run_vitals"),
    # scoreboard_publisher
    "DEFAULT_SCOREBOARD_FILENAME": ("fractalpus.vitals.scoreboard_publisher", "DEFAULT_SCOREBOARD_FILENAME"),
    "SCOREBOARD_SCHEMA_VERSION": ("fractalpus.vitals.scoreboard_publisher", "SCOREBOARD_SCHEMA_VERSION"),
    "UNMEASURED": ("fractalpus.vitals.scoreboard_publisher", "UNMEASURED"),
    "collect_scoreboard_metrics": ("fractalpus.vitals.scoreboard_publisher", "collect_scoreboard_metrics"),
    "publish_scoreboard": ("fractalpus.vitals.scoreboard_publisher", "publish_scoreboard"),
    "render_scoreboard_markdown": ("fractalpus.vitals.scoreboard_publisher", "render_scoreboard_markdown"),
    # wave_verifier_live_dispatch
    "WAVE_VERIFIER_DISPATCH_SCHEMA_VERSION": ("fractalpus.vitals.wave_verifier_live_dispatch", "SCHEMA_VERSION"),
    "VerifierReceipt": ("fractalpus.vitals.wave_verifier_live_dispatch", "VerifierReceipt"),
    "VerifierSpec": ("fractalpus.vitals.wave_verifier_live_dispatch", "VerifierSpec"),
    "WaveVerifierBatchReceipt": ("fractalpus.vitals.wave_verifier_live_dispatch", "WaveVerifierBatchReceipt"),
    "build_default_wave_verifier_registry": ("fractalpus.vitals.wave_verifier_live_dispatch", "build_default_wave_verifier_registry"),
    "dispatch_wave_verifiers": ("fractalpus.vitals.wave_verifier_live_dispatch", "dispatch_wave_verifiers"),
}


def _load_checks_hygiene() -> Any:
    import fractalpus.vitals.checks_hygiene as _mod

    return _mod


def _load_checks_topology() -> Any:
    import fractalpus.vitals.checks_topology as _mod

    return _mod


def _load_degraded_organ_reconciler() -> Any:
    import fractalpus.vitals.degraded_organ_reconciler as _mod

    return _mod


def _load_degraded_organs_drilldown() -> Any:
    import fractalpus.vitals.degraded_organs_drilldown as _mod

    return _mod


def _load_foom_receipt_compiler() -> Any:
    import fractalpus.vitals.foom_receipt_compiler as _mod

    return _mod


def _load_friction_radar() -> Any:
    import fractalpus.vitals.friction_radar as _mod

    return _mod


def _load_observer() -> Any:
    import fractalpus.vitals.observer as _mod

    return _mod


def _load_pqc_slo_telemetry_exporter() -> Any:
    import fractalpus.vitals.pqc_slo_telemetry_exporter as _mod

    return _mod


def _load_reporting() -> Any:
    import fractalpus.vitals.reporting as _mod

    return _mod


def _load_runner() -> Any:
    import fractalpus.vitals.runner as _mod

    return _mod


def _load_scoreboard_publisher() -> Any:
    import fractalpus.vitals.scoreboard_publisher as _mod

    return _mod


_STATIC_MODULE_LOADERS: dict[str, Any] = {
    "fractalpus.vitals.checks_hygiene": _load_checks_hygiene,
    "fractalpus.vitals.checks_topology": _load_checks_topology,
    "fractalpus.vitals.degraded_organ_reconciler": _load_degraded_organ_reconciler,
    "fractalpus.vitals.degraded_organs_drilldown": _load_degraded_organs_drilldown,
    "fractalpus.vitals.foom_receipt_compiler": _load_foom_receipt_compiler,
    "fractalpus.vitals.friction_radar": _load_friction_radar,
    "fractalpus.vitals.observer": _load_observer,
    "fractalpus.vitals.pqc_slo_telemetry_exporter": _load_pqc_slo_telemetry_exporter,
    "fractalpus.vitals.reporting": _load_reporting,
    "fractalpus.vitals.runner": _load_runner,
    "fractalpus.vitals.scoreboard_publisher": _load_scoreboard_publisher,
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
