"""Cohesive Strangler-Fig cell modules backing ``fractalpus.capability_discovery``.

All modules in this package must avoid importing ``fractalpus.capability_discovery``
directly so cold imports remain acyclic and fast.
"""

from __future__ import annotations

__all__ = [
    "action_index",
    "environment_probe",
    "gap_analysis_and_bridges",
    "policy_and_ledger",
    "surface_catalog",
]
