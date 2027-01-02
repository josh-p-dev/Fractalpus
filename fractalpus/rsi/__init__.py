"""Fractalpus RSI package with lazy PEP 562 exports."""

from __future__ import annotations

import importlib
from typing import Any

_SUBMODULES: tuple[str, ...] = (
    "_io",
    "events",
    "immutable_rails",
    "lineage",
    "consult",
    "harvest",
    "harvest_evidence_verifier",
    "retire",
    "retire_safety_verifier",
    "adapter",
    "cli",
    "anomaly_and_synthesis",
    "autopr",
    "capability_proof",
    "causal_memory",
    "daemon",
    "ephemeral_promoter",
    "experiment",
    "loop",
    "pareto_evolver",
    "pareto_evolver_verifier",
    "policy_mutator",
    "reflective_mutator",
    "scar_compiler",
    "telemetry_miner",
    "wave_scorecard",
)

_SYMBOL_MAP: dict[str, tuple[str, str]] = {
    # Existing anomaly_and_synthesis exports
    "IDENTIFIER_RE": (".anomaly_and_synthesis", "IDENTIFIER_RE"),
    "validate_identifier": (".anomaly_and_synthesis", "validate_identifier"),
    "AnomalyEvent": (".anomaly_and_synthesis", "AnomalyEvent"),
    "AdaptiveAnomalyDetector": (".anomaly_and_synthesis", "AdaptiveAnomalyDetector"),
    "ProposalSynthesizer": (".anomaly_and_synthesis", "ProposalSynthesizer"),
    # Existing telemetry_miner exports
    "MASTTag": (".telemetry_miner", "MASTTag"),
    "SanitizedTraceRecord": (".telemetry_miner", "SanitizedTraceRecord"),
    "FrictionBottleneck": (".telemetry_miner", "FrictionBottleneck"),
    "TraceBundle": (".telemetry_miner", "TraceBundle"),
    "TelemetryMiner": (".telemetry_miner", "TelemetryMiner"),
    # events
    "EVENTS_SCHEMA_VERSION": (".events", "EVENTS_SCHEMA_VERSION"),
    "default_events_path": (".events", "default_events_path"),
    "make_event": (".events", "make_event"),
    "emit_event": (".events", "emit_event"),
    "read_events": (".events", "read_events"),
    # immutable_rails
    "IMMUTABLE_RAIL_EXIT_CODE": (".immutable_rails", "IMMUTABLE_RAIL_EXIT_CODE"),
    "ImmutableRailViolation": (".immutable_rails", "ImmutableRailViolation"),
    "check_path_immutable": (".immutable_rails", "check_path_immutable"),
    "check_config_mutation": (".immutable_rails", "check_config_mutation"),
    "check_diff_immutable": (".immutable_rails", "check_diff_immutable"),
    "assert_mutation_allowed": (".immutable_rails", "assert_mutation_allowed"),
    "build_sha256_manifest": (".immutable_rails", "build_sha256_manifest"),
    "verify_sha256_manifest": (".immutable_rails", "verify_sha256_manifest"),
    # lineage
    "LINEAGE_SCHEMA_VERSION": (".lineage", "LINEAGE_SCHEMA_VERSION"),
    "EvoTraceRejector": (".lineage", "EvoTraceRejector"),
    "record_lineage_entry": (".lineage", "record_lineage_entry"),
    "read_lineage": (".lineage", "read_lineage"),
    "MapElitesArchive3D": (".lineage", "MapElitesArchive3D"),
    # consult
    "consult_context": (".consult", "consult_context"),
    "enrich_launch_brief": (".consult", "enrich_launch_brief"),
    # harvest
    "harvest_wave": (".harvest", "harvest_wave"),
    # harvest_evidence_verifier
    "compute_record_digest": (".harvest_evidence_verifier", "compute_record_digest"),
    "compute_stream_sha384": (".harvest_evidence_verifier", "compute_stream_sha384"),
    "detect_duplicate_records": (
        ".harvest_evidence_verifier",
        "detect_duplicate_records",
    ),
    "detect_ordering_violations": (
        ".harvest_evidence_verifier",
        "detect_ordering_violations",
    ),
    "verify_harvest_evidence": (
        ".harvest_evidence_verifier",
        "verify_harvest_evidence",
    ),
    "verify_record_digest": (".harvest_evidence_verifier", "verify_record_digest"),
    # retire
    "audit_retirements": (".retire", "audit_retirements"),
    # retire_safety_verifier
    "verify_retire_candidate": (".retire_safety_verifier", "verify_retire_candidate"),
    "verify_retire_batch": (".retire_safety_verifier", "verify_retire_batch"),
    # adapter
    "on_launch_brief": (".adapter", "on_launch_brief"),
    "on_retire_closeout": (".adapter", "on_retire_closeout"),
    # pareto_evolver_verifier
    "VerifierFinding": (".pareto_evolver_verifier", "VerifierFinding"),
    "FrontierVerificationReport": (".pareto_evolver_verifier", "FrontierVerificationReport"),
    "PromotionCheckResult": (".pareto_evolver_verifier", "PromotionCheckResult"),
    "verify_frontier": (".pareto_evolver_verifier", "verify_frontier"),
    "verify_candidate_promotion": (".pareto_evolver_verifier", "verify_candidate_promotion"),
    "verify_frontier_transition": (".pareto_evolver_verifier", "verify_frontier_transition"),
}

__all__ = [*_SUBMODULES, *_SYMBOL_MAP.keys()]


def __getattr__(name: str) -> Any:
    if name in _SUBMODULES:
        module = importlib.import_module(f".{name}", __name__)
        globals()[name] = module
        return module
    spec = _SYMBOL_MAP.get(name)
    if spec is not None:
        mod_name, attr_name = spec
        module = importlib.import_module(mod_name, __name__)
        value = getattr(module, attr_name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(__all__))
