"""Deterministic post-wave RSI forensics miner and disjoint wave-plan proposer.

Thin facade over modular cells in ``fractalpus.rsi_propose_cells``.
Pure Python 3.10+ standard library, zero external dependencies, zero LLM tokens, cross-OS.

CLI usage:
    python -B scripts/rsi_propose.py --ops-dir <dir> [--out-plan <path>] [--out-md <path>]
        [--out-scars <path>] [--min-frequency 1] [--repo <owner/repo>] [--json] [--summary]
    python -B scripts/rsi_propose.py --self-test [--summary]

Exit codes:
    0  Proposal generated (or --self-test passed).
    2  Invalid CLI arguments or missing/unreadable --ops-dir.
    3  Immutable rail violation or fail-closed rail validation failure.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent


def _unify_rsi_propose_module_aliases() -> None:
    """Keep ``scripts.rsi_propose`` and ``rsi_propose`` bound to one module object."""
    if __name__ not in ("scripts.rsi_propose", "rsi_propose"):
        return
    current_mod = sys.modules.get(__name__)
    if current_mod is None:
        return
    sys.modules.setdefault("scripts.rsi_propose", current_mod)
    sys.modules.setdefault("rsi_propose", current_mod)
    scripts_pkg = sys.modules.get("scripts")
    if scripts_pkg is not None and not hasattr(scripts_pkg, "rsi_propose"):
        setattr(scripts_pkg, "rsi_propose", current_mod)


_unify_rsi_propose_module_aliases()


def _load_pkg_init(pkg_name: str, init_path: pathlib.Path) -> Any:
    """Load a ``fractalpus.*`` package by file path when ``PYTHONPATH=""``."""
    existing = sys.modules.get(pkg_name)
    if existing is not None and pathlib.Path(getattr(existing, "__file__", "")).resolve() == init_path.resolve():
        return existing
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        str(init_path),
        submodule_search_locations=[str(init_path.parent)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {init_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(pkg_name, None)
        raise
    return mod


def _bootstrap_rsi_propose_cells() -> Any:
    """Bootstrap ``fractalpus.rsi_propose_cells`` with active facade binding."""
    repo_pkg_init = _THIS_DIR.parent / "fractalpus" / "__init__.py"
    if repo_pkg_init.is_file():
        _load_pkg_init("fractalpus", repo_pkg_init)
    cells_init = _THIS_DIR.parent / "fractalpus" / "rsi_propose_cells" / "__init__.py"
    if cells_init.is_file():
        cells_mod = _load_pkg_init("fractalpus.rsi_propose_cells", cells_init)
    else:
        import fractalpus.rsi_propose_cells as cells_mod  # type: ignore[no-redef]
    cells_mod.set_facade_module(sys.modules.get(__name__))
    return cells_mod


_CELLS_MOD = _bootstrap_rsi_propose_cells()

from fractalpus.rsi_propose_cells import (  # noqa: E402,F401
    DETECTOR_CATEGORIES,
    IMMUTABLE_RAIL_EXIT_CODE,
    MAST_CODES,
    MAX_SCAR_LINE_CHARS,
    REQUIRED_DONE_KEYS,
    ImmutableRailViolation,
    _ANTI_SERIAL_CATEGORY,
    _ANTI_SERIAL_MAST_CODE,
    _ANTISERIAL_SOURCE_PRIORITY,
    _BASE_TEST_FILE_RE,
    _BUILT_IN_WAVE_GUARD_IDS,
    _CATEGORY_META,
    _COUNTERFACTUAL_MISSED_TEST_PRS,
    _ERROR_TEXT_RE,
    _FILE_HASH_CACHE,
    _FULL_MATRIX_CMD_RE,
    _FULL_TEST_PATH_RE,
    _HEX64_RE,
    _HIGH_TURN_LIMIT,
    _HOOK_BLOCK_RE,
    _IMMUTABLE_RAIL_IMPORT_ERROR,
    _MAST_CODE_RE,
    _PAPERWORK_SIGNATURES,
    _PRIORITY_WEIGHT,
    _RESET_TEXT_RE,
    _SCAR_SAFE_TARGET_CHARS,
    _SEVERITY_KEYS,
    _SLUG_RE,
    _STALL_OR_ERROR_STATUSES,
    _STALL_TEXT_RE,
    _STEPS_REASON_RE,
    _STEP_LIMIT_L0,
    _STEP_LIMIT_L1,
    _TEST_COVERAGE_KEYS,
    _VALID_DONE_STATUSES,
    _WS_RE,
    _atomic_write_text,
    _bounded_scar,
    _build_challenger_prompt,
    _build_default_challenger_cmd,
    _build_parent_children_graph,
    _build_parser,
    _capture_candidate_patch,
    _check_antiserial_pathologies,
    _check_missing_metadata,
    _check_step_blowup,
    _claim_unique_glob,
    _cleanup_temp_dir,
    _collect_plan_target_paths,
    _count_diff_lines,
    _count_leaks,
    _deduplicate_antiserial_records,
    _default_severity_counts,
    _default_worktree_root,
    _detect_hollow_chains,
    _execute_candidate,
    _extract_cid,
    _extract_covered_tests,
    _extract_explicit_child_count,
    _extract_l3_subagents_count,
    _extract_launch_ts,
    _extract_mast_codes,
    _extract_parent_cid,
    _extract_record_level,
    _extract_record_steps,
    _extract_touched_files_count,
    _extract_wall_sec_wasted_churn,
    _extract_wave_records,
    _file_ast_or_sha_hash,
    _finding_rank_key,
    _glob_to_segs,
    _has_magic,
    _has_nested_hollow_chain,
    _import_gh_board,
    _is_coordinator_role_or_slot,
    _is_graveyard_name,
    _is_hook_telemetry_name,
    _is_int,
    _is_num,
    _is_registry_or_manifest_name,
    _is_sniper_record,
    _is_test_coverage_key,
    _is_transcript_name,
    _is_valid_wave_payload,
    _kill_process_tree,
    _load_immutable_rails,
    _merge_antiserial_entry,
    _new_event,
    _norm_level,
    _parse_iso_utc,
    _parse_valid_e_value,
    _rel_posix,
    _resolve_challenger_model,
    _resolve_repo_root,
    _run_argv,
    _run_git,
    _safe_float,
    _safe_load_json,
    _safe_load_jsonl,
    _scan_text_signals,
    _scar_json_line,
    _segment_matches,
    _segments_overlap,
    _short_text,
    _slugify,
    _split_cmd,
    _stable_hash8,
    _utc_now_iso,
    _validate_proposal_immutable_rails,
    _verify_challenger_receipt,
    assert_mutation_allowed,
    build_scars,
    build_wave_plan,
    ci_router,
    classify_findings,
    compile_code_guards,
    compile_wave_guards,
    enforce_disjoint_plan,
    evaluate_ci_fail_loop_guard,
    find_glob_overlaps,
    generate_report,
    get_compiled_guards_vitals,
    globs_overlap,
    graveyard_graph,
    guard_impacted_test_coverage,
    guard_l3_atomic_fanout,
    guard_min_fanout_or_sniper,
    guard_no_coordinator_serial_churn,
    harvest_friction_runs,
    load_sibling_module,
    main,
    mine_ops_dir,
    normalize_glob,
    render_markdown_brief,
    run_borax_tournament,
    run_prepush_guards,
    run_self_test,
    run_wave_guards,
    triage_scars,
    try_load_sibling_module,
)

if __name__ == "__main__":
    raise SystemExit(main())
