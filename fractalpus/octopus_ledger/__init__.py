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


def __getattr__(name: str) -> Any:
    if name in _CENSUS_EXPORTS:
        from . import census

        return getattr(census, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "EFFECTIVENESS_STATES",
    "EXECUTION_MODES",
    "LEDGER_FILENAME",
    "SCHEMA_VERSION",
    "VALID_EVENT_TYPES",
    "ORGAN_STATUSES",
    "OrganInstrumentationSpan",
    "discover_organs",
    "emit_decision_effect",
    "emit_organ_event",
    "format_census_digest",
    "instrument_organ",
    "read_ledger_events",
    "record_organ_activation",
    "resolve_ledger_path",
    "run_organ_census",
    "summarize_ledger",
]
