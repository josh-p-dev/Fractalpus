"""Cohesive cell modules decomposed from ``scripts/check_organ_wiring.py``.

Architecture (strict acyclic layering, zero circular imports):
  - Layer 0: ``policy_constants_cell`` (constants, regexes, helper re-exports, path predicates)
  - Layer 1: ``exemptions_cell``, ``consumption_analysis_cell``, ``static_scanners_cell``,
             ``blood_native_cell``, ``git_ledger_cell``, ``entrypoint_tests_cell``
  - Layer 2: ``python_graph_cell`` (AST/regex Python import graph + multiprocessing worker)
  - Layer 3: ``audit_engine_cell`` (``audit_organ_wiring``, ``audit_cli_shelfware``)
  - Layer 4: ``reachability_reporting_cell`` (entrypoint reachability + text formatters)
"""

from __future__ import annotations

CELL_MODULES: tuple[str, ...] = (
    "policy_constants_cell",
    "exemptions_cell",
    "consumption_analysis_cell",
    "static_scanners_cell",
    "blood_native_cell",
    "git_ledger_cell",
    "entrypoint_tests_cell",
    "python_graph_cell",
    "audit_engine_cell",
    "reachability_reporting_cell",
)

__all__ = ["CELL_MODULES"]
