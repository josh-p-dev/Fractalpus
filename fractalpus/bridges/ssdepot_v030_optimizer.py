"""Thin compatibility shim delegating to ``fractalpus.bridges.ssdepot_client``.

Dynamic, fail-open, 100%-lazy-import bridge for ``smartscript-depot`` v0.3.0+
frontier pillars (optimizer, verification, ledger, causal). All live
implementations now reside in :mod:`fractalpus.bridges.ssdepot_client`.
"""

from __future__ import annotations

from fractalpus.bridges.ssdepot_client import (
    DEFAULT_LEDGER_DB_PATH,
    FRONTIER_CAPABILITY_PROBES,
    MISSING_FRONTIER_HINT,
    diff_ledger_runs,
    inspect_ledger,
    optimize_and_verify_dag,
    probe_optimizer_replay_capabilities,
    run_counterfactual_blame,
)

__all__ = [
    "DEFAULT_LEDGER_DB_PATH",
    "FRONTIER_CAPABILITY_PROBES",
    "MISSING_FRONTIER_HINT",
    "diff_ledger_runs",
    "inspect_ledger",
    "optimize_and_verify_dag",
    "probe_optimizer_replay_capabilities",
    "run_counterfactual_blame",
]
