"""Backward-compat facade re-exporting SmartScript execution from `dag_executor`.

# Reason: Preserves legacy `runtime_cells.executor` imports during Wave 4A executor unification (#3805). Expiry: 2027-03-01
"""

from __future__ import annotations

from fractalpus.smartscripts.dag_executor import (
    _record_live_cerebellum_trajectory,
    run_skill,
)

__all__ = ["_record_live_cerebellum_trajectory", "run_skill"]
