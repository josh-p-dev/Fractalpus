#!/usr/bin/env python3
"""Deprecated backward-compatible shim for ``scripts/speculative_race.py``.

Re-exports the live topology race API merged into ``scripts/speculative_race.py``
and enforces non-zero exit code on total failure / non-live evidence in ``main()``.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
import warnings

try:
    from scripts._sibling_loader import load_sibling_module as _load_sibling_module
except ImportError:
    try:
        from _sibling_loader import load_sibling_module as _load_sibling_module  # type: ignore[no-redef]
    except ImportError:
        _sl_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        _sl_spec = importlib.util.spec_from_file_location("scripts._sibling_loader", _sl_path)
        if _sl_spec is None or _sl_spec.loader is None:
            raise ImportError(f"Unable to load _sibling_loader from {_sl_path}")
        _sl_mod = importlib.util.module_from_spec(_sl_spec)
        sys.modules.setdefault("scripts._sibling_loader", _sl_mod)
        _sl_spec.loader.exec_module(_sl_mod)
        _load_sibling_module = _sl_mod.load_sibling_module

warnings.warn(
    "scripts/live_topology_race.py is deprecated; use scripts/speculative_race.py instead.",
    DeprecationWarning,
    stacklevel=2,
)

try:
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
except ImportError:
    _sr_mod = _load_sibling_module(
        "speculative_race",
        base_dir=Path(__file__).resolve().parent,
        cache_name="scripts.speculative_race",
    )
    CONTESTANTS = _sr_mod.CONTESTANTS
    VALID_EVIDENCE_MODES = _sr_mod.VALID_EVIDENCE_MODES
    AcceptanceResult = _sr_mod.AcceptanceResult
    ContestantResult = _sr_mod.ContestantResult
    CostBreakdown = _sr_mod.CostBreakdown
    _build_report = _sr_mod._build_report
    _execute_contestant_command = _sr_mod._execute_contestant_command
    _load_spec = _sr_mod._load_spec
    build_parser = _sr_mod.build_live_parser
    create_isolated_worktree = _sr_mod.create_isolated_worktree
    format_text_summary = _sr_mod.format_text_summary
    get_diff_summary = _sr_mod.get_diff_summary
    main = _sr_mod.live_main
    make_anonymized_patch_id = _sr_mod.make_anonymized_patch_id
    parse_pytest_results = _sr_mod.parse_pytest_results
    rotated_order = _sr_mod.rotated_order
    run_blind_acceptance = _sr_mod.run_blind_acceptance
    run_race = _sr_mod.run_live_race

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
