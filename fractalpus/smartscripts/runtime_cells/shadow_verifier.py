"""Backward-compat facade re-exporting shadow verification helpers from `dag_executor`.

# Reason: Preserves legacy `runtime_cells.shadow_verifier` imports during Wave 4A executor unification (#3805). Expiry: 2027-03-01
"""

from __future__ import annotations

from fractalpus.smartscripts.dag_executor import (
    get_skill_status,
    retire_skill,
    shadow_verify_skill,
    update_capability_index,
    verify_deterministic_replay,
)

__all__ = [
    "get_skill_status",
    "retire_skill",
    "shadow_verify_skill",
    "update_capability_index",
    "verify_deterministic_replay",
]
