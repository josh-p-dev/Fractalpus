"""Empirical cross-wave RSI telemetry aggregator for Fractalpus.

Pure Python 3.10+ standard library, zero external dependencies, cross-OS.

CLI usage:
    python -B scripts/rsi_metrics.py [--ops-dir PATH] [--format {text,json,md} | --json | --markdown] [--summary] [--out PATH] [--min-samples N]
    python -B scripts/rsi_metrics.py --self-test

Exit codes:
    0  Report generated successfully.
    2  Invalid CLI arguments or missing/unreadable ops directory.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path = [_REPO_ROOT, *sys.path]

from fractalpus.strangler_cells.rsi_metrics_helpers import (
    DEFAULT_MIN_SAMPLES as _DEFAULT_MIN_SAMPLES,
)
from fractalpus.strangler_cells.rsi_metrics_helpers import (
    LEVEL_BASE_DEPTH as _LEVEL_BASE_DEPTH,
)
from fractalpus.strangler_cells.rsi_metrics_helpers import (
    _build_tree_structure,
    _fmt_duration,
    _fmt_optional_metric,
    _format_compact_summary,
    _format_tree_node_label,
    _is_number,
    _natural_wave_key,
    _norm_level,
    _norm_role,
    _normalize_tree_records,
    _strip_internal_fields,
    _tree_node_sort_key,
    compute_wave_deltas,
    detect_parent_cid_anomalies,
    levenshtein_distance,
    render_ascii_tree,
    render_markdown,
    render_text,
)
from scripts.rsi_metrics_cells.common import (
    _CI_FAIL_TEXT_RE,
    _COMPLETED_STATUSES,
    _DEFAULT_BRAIN_DIR,
    _EXPLICIT_LEVELS,
    _FAILED_OR_BLOCKED_STATUSES,
    _L3_SUBAGENT_TOKEN_RE,
    _L3_TOKEN_RE,
    _LIGHTWEIGHT_ROLES,
    _NON_WAVE_TOP_DIRS,
    _OPS_HINT_TOKENS,
    _OPS_ROLES,
    _PACKAGING_TEXT_RE,
    _SCORECARD_DOWNGRADE_MIN_TELEMETRY,
    _SCORECARD_HIGH_COMPACTION_RATE,
    _SCORECARD_HIGH_HANDOFF_RATE,
    _SCORECARD_HIGH_SUCCESS,
    _SCORECARD_LIGHT_COST_MAX,
    _SCORECARD_LIGHT_STEPS_MAX,
    _SCORECARD_LOW_SUCCESS,
    _STEPS_REASON_RE,
    _STRATEGY_ROLES,
    _TERMINAL_STATUSES,
    _THIRD_PARTY_LLAMA_RE,
    _TIER_COST_RANK,
    _TIER_COST_UNITS,
    _UUID_CID_RE,
    _VERIFIER_ROLES,
    _WAVE_DIR_RE,
    _WAVE_NUM_RE,
    _WINDOWS_CI_TEXT_RE,
    _atomic_write_text,
    _classify_model_tier,
    _infer_wave_from_output_dir,
    _infer_wave_from_path,
    _is_finite_nonneg_number,
    _is_registry_or_manifest_name,
    _is_valid_uuid_cid,
    _load_config_loader,
    _load_json_file,
    _parse_iso_utc,
    _rel_label,
    _resolve_default_ops_dir,
    _unlinked_cid,
    _utc_now_iso,
    load_sibling_module,
    try_load_sibling_module,
)
from scripts.rsi_metrics_cells.metrics import (
    _PLURAL_COUNTER_KEYS,
    _classify_ops_or_strategy,
    _compute_depth_telemetry,
    _compute_group_metrics,
    _compute_tree_depths,
    _count_flag_or_int,
    _max_concurrency,
    _record_end,
    _record_start,
    _tier_cost_unit,
)
from scripts.rsi_metrics_cells.recommendations import (
    _build_recommendations,
    _dominant_tier,
    _evaluate_role_tier,
    _is_l3_epoch_wave,
    _percentile,
    build_role_scorecards,
    recommend_role_overrides,
)
from scripts.rsi_metrics_cells.records import (
    _apply_optional_telemetry,
    _canonicalize_goal_id,
    _dedupe_near_miss_truncated_cids,
    _extract_canonical_goals,
    _extract_steps_from_reasons,
    _is_accepted_goal_record,
    _merge_mast_buckets,
    _merge_records,
    _merge_unique_int_list,
    _merge_unique_str_list,
    _new_record,
    _parse_nonneg_int_strict,
    _set_level_with_precedence,
    _set_status_with_precedence,
    _set_wave,
)
from scripts.rsi_metrics_cells.report import (
    build_report,
)
from scripts.rsi_metrics_cells.scanner import (
    scan_ops_dir,
)
from scripts.rsi_metrics_cells.self_test import (
    _run_self_test as _cell_run_self_test,
)
from scripts.rsi_metrics_cells.transcripts import (
    _backfill_from_transcripts,
    _derive_mast_failure_buckets,
    _extract_nonzero_exit_code_count,
    _is_helium_low_model,
    _parse_transcript_jsonl,
    compute_efficiency_metrics,
)

__all__ = [
    "_CI_FAIL_TEXT_RE",
    "_COMPLETED_STATUSES",
    "_DEFAULT_BRAIN_DIR",
    "_DEFAULT_MIN_SAMPLES",
    "_EXPLICIT_LEVELS",
    "_FAILED_OR_BLOCKED_STATUSES",
    "_L3_SUBAGENT_TOKEN_RE",
    "_L3_TOKEN_RE",
    "_LEVEL_BASE_DEPTH",
    "_LIGHTWEIGHT_ROLES",
    "_NON_WAVE_TOP_DIRS",
    "_OPS_HINT_TOKENS",
    "_OPS_ROLES",
    "_PACKAGING_TEXT_RE",
    "_PLURAL_COUNTER_KEYS",
    "_SCORECARD_DOWNGRADE_MIN_TELEMETRY",
    "_SCORECARD_HIGH_COMPACTION_RATE",
    "_SCORECARD_HIGH_HANDOFF_RATE",
    "_SCORECARD_HIGH_SUCCESS",
    "_SCORECARD_LIGHT_COST_MAX",
    "_SCORECARD_LIGHT_STEPS_MAX",
    "_SCORECARD_LOW_SUCCESS",
    "_STEPS_REASON_RE",
    "_STRATEGY_ROLES",
    "_TERMINAL_STATUSES",
    "_THIRD_PARTY_LLAMA_RE",
    "_TIER_COST_RANK",
    "_TIER_COST_UNITS",
    "_UUID_CID_RE",
    "_VERIFIER_ROLES",
    "_WAVE_DIR_RE",
    "_WAVE_NUM_RE",
    "_WINDOWS_CI_TEXT_RE",
    "_apply_optional_telemetry",
    "_atomic_write_text",
    "_backfill_from_transcripts",
    "_build_parser",
    "_build_recommendations",
    "_build_tree_structure",
    "_canonicalize_goal_id",
    "_cell_run_self_test",
    "_classify_model_tier",
    "_classify_ops_or_strategy",
    "_compute_depth_telemetry",
    "_compute_group_metrics",
    "_compute_tree_depths",
    "_count_flag_or_int",
    "_dedupe_near_miss_truncated_cids",
    "_derive_mast_failure_buckets",
    "_dominant_tier",
    "_evaluate_role_tier",
    "_extract_canonical_goals",
    "_extract_nonzero_exit_code_count",
    "_extract_steps_from_reasons",
    "_fmt_duration",
    "_fmt_optional_metric",
    "_format_compact_summary",
    "_format_tree_node_label",
    "_infer_wave_from_output_dir",
    "_infer_wave_from_path",
    "_is_accepted_goal_record",
    "_is_finite_nonneg_number",
    "_is_helium_low_model",
    "_is_l3_epoch_wave",
    "_is_number",
    "_is_registry_or_manifest_name",
    "_is_valid_uuid_cid",
    "_load_config_loader",
    "_load_json_file",
    "_max_concurrency",
    "_merge_mast_buckets",
    "_merge_records",
    "_merge_unique_int_list",
    "_merge_unique_str_list",
    "_natural_wave_key",
    "_new_record",
    "_norm_level",
    "_norm_role",
    "_normalize_tree_records",
    "_parse_iso_utc",
    "_parse_nonneg_int_strict",
    "_parse_transcript_jsonl",
    "_percentile",
    "_record_end",
    "_record_start",
    "_rel_label",
    "_resolve_default_ops_dir",
    "_run_self_test",
    "_set_level_with_precedence",
    "_set_status_with_precedence",
    "_set_wave",
    "_strip_internal_fields",
    "_tier_cost_unit",
    "_tree_node_sort_key",
    "_unlinked_cid",
    "_utc_now_iso",
    "annotations",
    "build_report",
    "build_role_scorecards",
    "compute_efficiency_metrics",
    "compute_wave_deltas",
    "detect_parent_cid_anomalies",
    "levenshtein_distance",
    "load_sibling_module",
    "main",
    "recommend_role_overrides",
    "render_ascii_tree",
    "render_markdown",
    "render_text",
    "scan_ops_dir",
    "try_load_sibling_module",
]

def _run_self_test() -> int:
    return _cell_run_self_test(main_fn=main)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Aggregate empirical cross-wave RSI telemetry from Fractalpus ops artifacts."
    )
    parser.add_argument(
        "--ops-dir",
        default="",
        help="Path to the ops runtime directory (defaults to config_loader paths.ops_runtime_dir if configured).",
    )
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="Emit structured JSON report.")
    fmt.add_argument("--markdown", action="store_true", help="Emit Markdown summary report (default).")
    parser.add_argument(
        "--format",
        choices=("text", "json", "md"),
        default=None,
        help="Output format: text, json, or md (overrides default when provided).",
    )
    parser.add_argument("--out", default="", help="Optional output file path (written atomically).")
    parser.add_argument(
        "--min-samples",
        type=int,
        default=_DEFAULT_MIN_SAMPLES,
        help="Minimum sample size per role for role_overrides recommendations (default: 3, must be >= 1).",
    )
    parser.add_argument(
        "--brain-dir",
        default="",
        help="Optional Antigravity brain directory containing <cid>/.system_generated/logs/transcript.jsonl.",
    )
    parser.add_argument("--summary", action="store_true", help="Emit compact single-line JSON summary of key RSI metrics (<2KB).")
    parser.add_argument("--self-test", action="store_true", help="Run built-in unit self-test and exit.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.self_test:
        return _run_self_test()
    if args.min_samples < 1:
        print(f"Error: --min-samples must be >= 1, got {args.min_samples}", file=sys.stderr)
        return 2

    ops_raw = str(args.ops_dir or "").strip()
    ops_dir = Path(ops_raw) if ops_raw else _resolve_default_ops_dir()
    if ops_dir is None:
        print("Error: --ops-dir is required (no ops_runtime_dir resolved from config).", file=sys.stderr)
        return 2
    if not ops_dir.exists() or not ops_dir.is_dir():
        print(f"Error: --ops-dir does not exist or is not a directory: {ops_dir}", file=sys.stderr)
        return 2

    brain_raw = str(args.brain_dir or "").strip()
    brain_dir = Path(brain_raw) if brain_raw else None
    report = build_report(ops_dir, min_samples=args.min_samples, brain_dir=brain_dir)
    chosen_fmt = args.format
    if chosen_fmt is None:
        chosen_fmt = "json" if args.json else "md"
    else:
        if args.json and chosen_fmt != "json":
            print(f"Error: conflicting flags --json and --format {chosen_fmt}", file=sys.stderr)
            return 2
        if args.markdown and chosen_fmt != "md":
            print(f"Error: conflicting flags --markdown and --format {chosen_fmt}", file=sys.stderr)
            return 2

    if args.summary:
        format_summary = load_sibling_module("summary_emitter").format_summary
        output = format_summary(_format_compact_summary(report)) + "\n"
    elif chosen_fmt == "json":
        output = json.dumps(report, indent=2) + "\n"
    elif chosen_fmt == "text":
        output = render_text(report)
    else:
        output = render_markdown(report)

    out_path = str(args.out or "").strip()
    if out_path:
        _atomic_write_text(Path(out_path), output)
    else:
        sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
