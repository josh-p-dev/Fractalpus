"""Thin compatibility shim delegating to ``fractalpus.bridges.ssdepot_client``.

Dynamic, fail-open capability bridge for ``smartscript-depot`` (v0.2.0 / v0.2.1+).
All live implementations now reside in :mod:`fractalpus.bridges.ssdepot_client`.
"""

from __future__ import annotations

from fractalpus.bridges.ssdepot_client import (
    CAPABILITY_PROBES,
    DEPOT_CONTEXT_DESCEND_URI,
    MISSING_DEPOT_HINT,
    descend_context,
    explain_dag,
    probe_depot_capabilities,
    run_race,
)

__all__ = [
    "CAPABILITY_PROBES",
    "DEPOT_CONTEXT_DESCEND_URI",
    "MISSING_DEPOT_HINT",
    "descend_context",
    "explain_dag",
    "probe_depot_capabilities",
    "run_race",
]
