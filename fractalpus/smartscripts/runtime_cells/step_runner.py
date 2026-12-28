"""Backward-compat facade re-exporting step execution helpers from `dag_executor`.

# Reason: Preserves legacy `runtime_cells.step_runner` imports during Wave 4A executor unification (#3805). Expiry: 2027-03-01
"""

from __future__ import annotations

from fractalpus.smartscripts.dag_executor import (
    execute_step,
    execute_step_once,
    get_stats,
    render_step_params,
    run_canary_recovery,
    validate_inputs,
)

__all__ = [
    "execute_step",
    "execute_step_once",
    "get_stats",
    "render_step_params",
    "run_canary_recovery",
    "validate_inputs",
]
