#!/usr/bin/env python3
"""Deprecated backward-compatible shim for ``scripts/speculative_race.py``.

Re-exports the live topology race API merged into ``scripts/speculative_race.py``
and enforces non-zero exit code on total failure / non-live evidence in ``main()``.
"""

from __future__ import annotations

import sys
from pathlib import Path
import warnings

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

warnings.warn(
    "scripts/live_topology_race.py is deprecated; use scripts/speculative_race.py instead.",
    DeprecationWarning,
    stacklevel=2,
)

from scripts.speculative_race import (  # noqa: E402, F401
    CONTESTANTS,
    VALID_EVIDENCE_MODES,
    AcceptanceResult,
    ContestantResult,
    CostBreakdown,
    _build_report,
    _execute_contestant_command,
    _load_spec,
    build_live_parser as build_parser,
    create_isolated_worktree,
    format_text_summary,
    get_diff_summary,
    live_main as main,
    make_anonymized_patch_id,
    parse_pytest_results,
    rotated_order,
    run_blind_acceptance,
    run_live_race as run_race,
)

__all__ = [
    "CONTESTANTS",
    "VALID_EVIDENCE_MODES",
    "AcceptanceResult",
    "ContestantResult",
    "CostBreakdown",
    "_build_report",
    "_execute_contestant_command",
    "_load_spec",
    "build_parser",
    "create_isolated_worktree",
    "format_text_summary",
    "get_diff_summary",
    "main",
    "make_anonymized_patch_id",
    "parse_pytest_results",
    "rotated_order",
    "run_blind_acceptance",
    "run_race",
]

if __name__ == "__main__":
    raise SystemExit(main())
