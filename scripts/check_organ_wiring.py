#!/usr/bin/env python3
"""Fail-Closed Must-Be-Wired CI Gate & Blood-Aware Wiring Auditor (Rev 61 + Rev 62).

Pure Python 3.10+ stdlib (``python -I`` / ``PYTHONPATH=""`` safe).

Thin CLI + compatibility facade over ``scripts/organ_wiring_cells/`` (SING-39A).
All public and internal symbols remain re-exported by identity for 100% caller
and test parity.

Enforces 4 mandatory rules + Rev 62 Pillars 4 & 6:
  - RULE 1 (Reachability + Real Downstream Consumption): Every non-exempt organ
    under ``fractalpus/`` or ``fractalpus-native/`` must be statically reachable
    from a live non-test entrypoint AND have real downstream consumption (not an
    unused import, TYPE_CHECKING-only import, or silently swallowed no-op call).
  - RULE 2 (No sys.modules-Only Dead Wiring): Rejects ``sys.modules.get('fractalpus.*')``
    without a real import fallback in the same scope.
  - RULE 3 (Live Entrypoint Behavioral Test): Every PR introducing a new organ
    must include a test invoking a live entrypoint with behavioral assertions.
  - RULE 4 (Ledger Provenance Schema): Every write to ``capability_ledger.jsonl``
    must pass canonical string provenance ('live_execution' | 'dry_run' | 'synthetic_test').
  - PILLAR 4 (Reverse Inactivity Interpretation): Organs with ``invoked == 0`` are
    classified as ``INTEGRATION_GAP`` or ``UNREALIZED_POTENTIAL`` — NEVER compost/delete.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

_REPO_ROOT_PATH = Path(__file__).resolve().parent.parent
_REPO_ROOT_STR = str(_REPO_ROOT_PATH)
if _REPO_ROOT_STR not in sys.path:
    sys.path = [_REPO_ROOT_STR, *sys.path]

try:
    from scripts import _quality_gate_cli
except ImportError:
    import _quality_gate_cli  # type: ignore[no-redef]

from scripts.organ_wiring_cells import CELL_MODULES
from scripts.organ_wiring_cells.audit_engine_cell import (
    audit_cli_shelfware,
)
from scripts.organ_wiring_cells.audit_engine_cell import (
    audit_organ_wiring as _audit_organ_wiring,
)
from scripts.organ_wiring_cells.blood_native_cell import (
    _BLOOD_COMMENT_OR_STR_RE,
    _BLOOD_GENERIC_SYMBOLS,
    _BLOOD_MANIFEST_NAMES,
    _BLOOD_TOP_LEVEL_DEF_RE,
    _check_blood_file_wiring,
    _check_rs_file_wiring,
    _extract_blood_defined_symbols,
    _find_blood_package_root,
    _is_rs_test_or_entry,
    _is_within_dir,
    _normalize_changed_files,
    _strip_blood_comments,
    discover_blood_workspace,
)
from scripts.organ_wiring_cells.consumption_analysis_cell import (
    _consumed_symbols_for_target,
    _consumer_uses_target,
    _dynamic_import_consumed,
    _extract_consumed_symbols_map,
    _extract_import_alias_map,
    _scope_has_real_consumption,
    _walk_scope_nodes,
)
from scripts.organ_wiring_cells.entrypoint_tests_cell import (
    _check_blood_live_entrypoint_test,
    _check_python_live_entrypoint_test,
    _collect_live_python_runtime_sources,
    _has_real_blood_source,
    _has_real_downstream_consumption,
    _is_cellular_python_wired_blood_crate,
    _is_nontrivial_assert,
    _test_has_behavioral_assertion,
    _test_invokes_entrypoint_ast,
)
from scripts.organ_wiring_cells.exemptions_cell import (
    parse_active_hooks_from_json,
    parse_cli_only_exemption,
    parse_wiring_exemption,
)
from scripts.organ_wiring_cells.git_ledger_cell import (
    _discover_removed_wiring_targets,
    _emit_gate_ledger_receipt,
    _git_changed_files,
    _read_invoked_counts,
)
from scripts.organ_wiring_cells.policy_constants_cell import (
    _AMBIGUOUS_IMPORT_RE,
    _ANY_DYN_LOADER_RE,
    _AUTONOMIC_ORGAN_PREFIXES,
    _BLOOD_DEP_PATH_RE,
    _BLOOD_EMPTY_CAPS_RE,
    _BLOOD_FORMAL_VERIFY_DEP_RE,
    _BLOOD_MEMBERS_RE,
    _BLOOD_PKG_ENTRY_RE,
    _BLOOD_PKG_NAME_RE,
    _BLOOD_QUOTED_RE,
    _BLOOD_TEST_FN_RE,
    _CLI_ONLY_TAG_RE,
    _CLI_PASSIVE_ENTRYPOINTS,
    _DYN_IMPORT_KIND_RE,
    _DYN_IMPORT_LIT_RE,
    _EXCLUDED_BLOOD_DIRS,
    _EXCLUDED_PYTHON_DIRS,
    _EXCLUDED_SCAN_DIRS,
    _EXEMPT_FIELDS_RE,
    _EXEMPT_TAG_RE,
    _HOOK_PY_PATH_RE,
    _IDENT_RE,
    _IMPORT_STMT_RE,
    _KNOWN_LIVE_ENTRYPOINTS,
    _LEDGER_CALL_NAMES,
    _LEDGER_WRITER_MARKERS,
    _RUNTIME_AUTONOMIC_ENTRYPOINTS,
    _RUNTIME_AUTONOMIC_SEAM_MODULES,
    _SUGGESTED_LIVE_SEAM_DIRS,
    _SUGGESTED_LIVE_SEAMS,
    CANONICAL_PROVENANCES,
    EXEMPT_BASENAMES,
    SCHEMA_VERSION,
    _add_exact_module,
    _build_import_mention_index,
    _collect_binding_refs,
    _collect_loaded_names,
    _collect_loaded_names_single,
    _declares_cell_registration,
    _extract_all_literal_names,
    _extract_dynamic_hook_edges,
    _extract_dynamic_import_literal,
    _extract_excluded_module_names,
    _extract_facade_getter_call_attrs,
    _extract_facade_getters,
    _extract_reexport_map,
    _extract_runtime_import_bindings,
    _is_all_assignment,
    _is_autonomic_organ_path,
    _is_cli_barrier_rel_path,
    _is_cli_shelfware_candidate,
    _is_runtime_autonomic_entrypoint,
    _is_silent_except_handler,
    _is_static_exempt_python,
    _is_test_rel_path,
    _is_type_checking_if,
    _iter_files_pruned,
    _iter_module_level_runtime_stmts,
    _iter_runtime_nodes,
    _module_package,
    _node_references_binding,
    _norm_path,
    _path_to_module_id,
    _refs_match_binding,
    _resolve_relative_import,
    _resolve_target_module,
    _strip_inline_py_comment,
    _wiring_helpers,
)
from scripts.organ_wiring_cells.python_graph_cell import (
    _WORKER_ALL_NODES,
    _WORKER_COMPUTE_RULE24,
    _WORKER_EDGES_ONLY,
    _WORKER_REL_PATHS,
    _analyze_chunk_worker,
    _analyze_python_module_summary,
    _build_python_graph,
    _init_worker_state,
)
from scripts.organ_wiring_cells.reachability_reporting_cell import (
    _format_cli_shelfware_text,
    _format_entrypoint_reachability_text,
    _format_text,
    _is_entrypoint_reachability_root,
    _is_same_package_init_barrel_edge,
    check_entrypoint_reachability,
)
from scripts.organ_wiring_cells.static_scanners_cell import (
    _is_bad_provenance_expr,
    _is_sys_modules_attr,
    scan_ledger_provenance,
    scan_sys_modules_dead_wiring,
)

__all__ = [
    "CANONICAL_PROVENANCES",
    "CELL_MODULES",
    "EXEMPT_BASENAMES",
    "SCHEMA_VERSION",
    "_AMBIGUOUS_IMPORT_RE",
    "_ANY_DYN_LOADER_RE",
    "_AUTONOMIC_ORGAN_PREFIXES",
    "_BLOOD_COMMENT_OR_STR_RE",
    "_BLOOD_DEP_PATH_RE",
    "_BLOOD_EMPTY_CAPS_RE",
    "_BLOOD_FORMAL_VERIFY_DEP_RE",
    "_BLOOD_GENERIC_SYMBOLS",
    "_BLOOD_MANIFEST_NAMES",
    "_BLOOD_MEMBERS_RE",
    "_BLOOD_PKG_ENTRY_RE",
    "_BLOOD_PKG_NAME_RE",
    "_BLOOD_QUOTED_RE",
    "_BLOOD_TEST_FN_RE",
    "_BLOOD_TOP_LEVEL_DEF_RE",
    "_CLI_ONLY_TAG_RE",
    "_CLI_PASSIVE_ENTRYPOINTS",
    "_DYN_IMPORT_KIND_RE",
    "_DYN_IMPORT_LIT_RE",
    "_EXCLUDED_BLOOD_DIRS",
    "_EXCLUDED_PYTHON_DIRS",
    "_EXCLUDED_SCAN_DIRS",
    "_EXEMPT_FIELDS_RE",
    "_EXEMPT_TAG_RE",
    "_HOOK_PY_PATH_RE",
    "_IDENT_RE",
    "_IMPORT_STMT_RE",
    "_KNOWN_LIVE_ENTRYPOINTS",
    "_LEDGER_CALL_NAMES",
    "_LEDGER_WRITER_MARKERS",
    "_RUNTIME_AUTONOMIC_ENTRYPOINTS",
    "_RUNTIME_AUTONOMIC_SEAM_MODULES",
    "_SUGGESTED_LIVE_SEAMS",
    "_SUGGESTED_LIVE_SEAM_DIRS",
    "_WORKER_ALL_NODES",
    "_WORKER_COMPUTE_RULE24",
    "_WORKER_EDGES_ONLY",
    "_WORKER_REL_PATHS",
    "ProcessPoolExecutor",
    "_add_exact_module",
    "_analyze_chunk_worker",
    "_analyze_python_module_summary",
    "_build_import_mention_index",
    "_build_python_graph",
    "_check_blood_file_wiring",
    "_check_blood_live_entrypoint_test",
    "_check_python_live_entrypoint_test",
    "_check_rs_file_wiring",
    "_collect_binding_refs",
    "_collect_live_python_runtime_sources",
    "_collect_loaded_names",
    "_collect_loaded_names_single",
    "_consumed_symbols_for_target",
    "_consumer_uses_target",
    "_declares_cell_registration",
    "_discover_removed_wiring_targets",
    "_dynamic_import_consumed",
    "_emit_gate_ledger_receipt",
    "_extract_all_literal_names",
    "_extract_blood_defined_symbols",
    "_extract_consumed_symbols_map",
    "_extract_dynamic_hook_edges",
    "_extract_dynamic_import_literal",
    "_extract_excluded_module_names",
    "_extract_facade_getter_call_attrs",
    "_extract_facade_getters",
    "_extract_import_alias_map",
    "_extract_reexport_map",
    "_extract_runtime_import_bindings",
    "_find_blood_package_root",
    "_format_cli_shelfware_text",
    "_format_entrypoint_reachability_text",
    "_format_text",
    "_git_changed_files",
    "_has_real_blood_source",
    "_has_real_downstream_consumption",
    "_init_worker_state",
    "_is_all_assignment",
    "_is_autonomic_organ_path",
    "_is_bad_provenance_expr",
    "_is_cellular_python_wired_blood_crate",
    "_is_cli_barrier_rel_path",
    "_is_cli_shelfware_candidate",
    "_is_entrypoint_reachability_root",
    "_is_nontrivial_assert",
    "_is_rs_test_or_entry",
    "_is_runtime_autonomic_entrypoint",
    "_is_same_package_init_barrel_edge",
    "_is_silent_except_handler",
    "_is_static_exempt_python",
    "_is_sys_modules_attr",
    "_is_test_rel_path",
    "_is_type_checking_if",
    "_is_within_dir",
    "_iter_files_pruned",
    "_iter_module_level_runtime_stmts",
    "_iter_runtime_nodes",
    "_module_package",
    "_node_references_binding",
    "_norm_path",
    "_normalize_changed_files",
    "_path_to_module_id",
    "_read_invoked_counts",
    "_refs_match_binding",
    "_resolve_relative_import",
    "_resolve_target_module",
    "_scope_has_real_consumption",
    "_strip_blood_comments",
    "_strip_inline_py_comment",
    "_test_has_behavioral_assertion",
    "_test_invokes_entrypoint_ast",
    "_walk_scope_nodes",
    "_wiring_helpers",
    "audit_cli_shelfware",
    "audit_organ_wiring",
    "check_entrypoint_reachability",
    "discover_blood_workspace",
    "main",
    "os",
    "parse_active_hooks_from_json",
    "parse_cli_only_exemption",
    "parse_wiring_exemption",
    "scan_ledger_provenance",
    "scan_sys_modules_dead_wiring",
    "sys",
]


def audit_organ_wiring(
    repo_root: Path,
    *,
    diff_base: str | None = None,
    changed_files: Sequence[str] | None = None,
    full_audit: bool = False,
    today: date | None = None,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Compatibility wrapper forwarding ``ProcessPoolExecutor`` for monkeypatch parity."""
    return _audit_organ_wiring(
        repo_root,
        diff_base=diff_base,
        changed_files=changed_files,
        full_audit=full_audit,
        today=today,
        emit_ledger=emit_ledger,
        _executor_cls=ProcessPoolExecutor,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail-closed Must-Be-Wired CI gate & Blood-aware organ wiring auditor."
    )
    _quality_gate_cli.add_common_gate_args(parser, json_dest="as_json")
    parser.add_argument("--diff-base", "--base", default=None, help="Git ref for diff-scoped PR gate.")
    parser.add_argument("--full-audit", action="store_true", help="Run repo-wide organ wiring census.")
    parser.add_argument(
        "--audit-cli-shelfware",
        action="store_true",
        help="Scan the whole repo for CLI-only autonomic shelfware modules.",
    )
    parser.add_argument(
        "--check-entrypoint-reachability",
        action="store_true",
        help=(
            "Check BFS reachability from real entrypoints "
            "(excluding same-package __init__.py barrel-only edges)."
        ),
    )
    parser.add_argument("--strict", action="store_true", help="Exit 1 on any finding or parse error.")
    parser.add_argument("--format", choices=("text", "json"), default="text", help="Output format.")
    parser.add_argument("--today", default=None, help="Override UTC date (YYYY-MM-DD) for expiry tests.")
    parser.add_argument("--no-ledger", action="store_true", help="Skip emitting capability_ledger.jsonl receipt.")
    args = parser.parse_args(argv)

    today_val = date.fromisoformat(args.today) if args.today else None
    if args.check_entrypoint_reachability:
        reach_report = check_entrypoint_reachability(Path(args.repo_root), today=today_val)
        if args.as_json or args.format == "json":
            print(json.dumps(reach_report, indent=2))
        else:
            print(_format_entrypoint_reachability_text(reach_report))
        if args.strict and not reach_report["passed"]:
            return 1
        return 0
    if args.audit_cli_shelfware:
        shelfware_report = audit_cli_shelfware(Path(args.repo_root), today=today_val)
        if args.as_json or args.format == "json":
            print(json.dumps(shelfware_report, indent=2))
        else:
            print(_format_cli_shelfware_text(shelfware_report))
        if args.strict and shelfware_report["count"] > 0:
            return 1
        return 0
    report = audit_organ_wiring(
        Path(args.repo_root),
        diff_base=args.diff_base,
        changed_files=args.changed_files,
        full_audit=args.full_audit,
        today=today_val,
        emit_ledger=not args.no_ledger,
    )
    if args.as_json or args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(_format_text(report))
    if (args.strict or report.get("mode") == "diff_gate") and not report["passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
