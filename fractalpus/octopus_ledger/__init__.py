"""Fractalpus universal capability ledger (Octopus Ledger).

Re-exports the lightweight stdlib-only emitter API directly, and lazily
re-exports census helpers via ``__getattr__`` to keep import overhead minimal.
"""

from __future__ import annotations

from typing import Any

from .emitter import (
    EFFECTIVENESS_STATES,
    EXECUTION_MODES,
    LEDGER_FILENAME,
    SCHEMA_VERSION,
    VALID_EVENT_TYPES,
    OrganInstrumentationSpan,
    emit_decision_effect,
    emit_organ_event,
    instrument_organ,
    read_ledger_events,
    record_organ_activation,
    resolve_ledger_path,
    summarize_ledger,
)

_CENSUS_EXPORTS = frozenset(
    {
        "ORGAN_STATUSES",
        "discover_organs",
        "format_census_digest",
        "run_organ_census",
    }
)

_SCHEMA_V2_EXPORTS = frozenset(
    {
        "CapabilityLedgerEventV2",
        "SCHEMA_VERSION_V2",
        "append_capability_event",
        "file_append_lock",
        "locked_append_jsonl_line",
        "normalize_legacy_row",
    }
)

_CAPABILITY_CACHE_EXPORTS = frozenset(
    {
        "CACHE_SCHEMA_VERSION",
        "CapabilityIndexCache",
        "CapabilityIndexSnapshot",
        "FileFingerprint",
        "HeadTextCache",
        "LedgerSummaryCache",
        "MtimeJsonCache",
        "collect_capability_manifest",
        "compute_file_fingerprint",
        "load_or_build_capability_index",
        "manifest_matches_disk",
        "manifests_match",
        "snapshot_manifest",
        "stat_matches_fingerprint",
    }
)


def __getattr__(name: str) -> Any:
    if name in _CENSUS_EXPORTS:
        from . import census

        return getattr(census, name)
    if name in _SCHEMA_V2_EXPORTS:
        from . import ledger_schema_v2

        return getattr(ledger_schema_v2, name)
    if name in _CAPABILITY_CACHE_EXPORTS:
        from . import capability_index_cache

        return getattr(capability_index_cache, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "CACHE_SCHEMA_VERSION",
    "EFFECTIVENESS_STATES",
    "EXECUTION_MODES",
    "LEDGER_FILENAME",
    "ORGAN_STATUSES",
    "SCHEMA_VERSION",
    "SCHEMA_VERSION_V2",
    "VALID_EVENT_TYPES",
    "CapabilityIndexCache",
    "CapabilityIndexSnapshot",
    "CapabilityLedgerEventV2",
    "FileFingerprint",
    "HeadTextCache",
    "LedgerSummaryCache",
    "MtimeJsonCache",
    "OrganInstrumentationSpan",
    "append_capability_event",
    "collect_capability_manifest",
    "compute_file_fingerprint",
    "discover_organs",
    "emit_decision_effect",
    "emit_organ_event",
    "file_append_lock",
    "format_census_digest",
    "instrument_organ",
    "load_or_build_capability_index",
    "locked_append_jsonl_line",
    "manifest_matches_disk",
    "manifests_match",
    "normalize_legacy_row",
    "read_ledger_events",
    "record_organ_activation",
    "resolve_ledger_path",
    "run_organ_census",
    "snapshot_manifest",
    "stat_matches_fingerprint",
    "summarize_ledger",
]
