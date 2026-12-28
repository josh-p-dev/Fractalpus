#!/usr/bin/env python3
"""Meta-RSI organizational vitals and anti-dormancy detector.

Thin backward-compatible CLI & re-export facade over ``fractalpus.vitals``.
Pure Python 3.10+ stdlib. Fully repo-agnostic: inspects only the supplied
``--repo-root`` and user-level configuration overlays. Never reads, logs, or
echoes ``JEV_API_KEY`` or any secret values.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


_LOCAL_LOAD_LOCK = threading.RLock()


def _ensure_local_fractalpus_package(repo_root: Path) -> None:
    """Load the checkout's ``fractalpus`` package when not already loaded."""
    if "fractalpus" in sys.modules:
        return
    with _LOCAL_LOAD_LOCK:
        if "fractalpus" in sys.modules:
            return
        local_fp = (repo_root / "fractalpus").resolve()
        init_path = local_fp / "__init__.py"
        if not init_path.is_file():
            return
        spec = importlib.util.spec_from_file_location(
            "fractalpus",
            str(init_path),
            submodule_search_locations=[str(local_fp)],
        )
        if spec is None or spec.loader is None:
            return
        module = importlib.util.module_from_spec(spec)
        if "fractalpus" not in sys.modules:
            sys.modules["fractalpus"] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                if sys.modules.get("fractalpus") is module:
                    sys.modules.pop("fractalpus", None)
                raise


_ensure_local_fractalpus_package(Path(__file__).resolve().parent.parent)

from fractalpus.vitals.common import (
    ALARM_REMEDIATION_HINTS,
    BOARD_AUDIT_CACHE_RELPATH,
    BOARD_AUDIT_CACHE_SCHEMA,
    CANONICAL_JEV_LABELS,
    FRACTALPUS_PKG_DIR,
    HEALTH_STATES,
    HIGH_EFFORT_GEARS,
    HUMAN_INTERVENTION_LEDGER,
    JEV_OUTCOMES_FILENAME,
    JEV_THRESHOLDS_FILENAME,
    KNOWN_LIVE_HOOK_KEYS,
    OBSERVER_RECOVERY_CONSECUTIVE_WITNESSED,
    REPO_ROOT,
    SCRIPTS_DIR,
    SEMVER_3_0_0,
    TERMINAL_WITNESS_STAGES,
    _ADVISORY_SEVERITY,
    _ASTRA_SCAN_MAX_DEPTH,
    _ASTRA_SCAN_MAX_DIRS,
    _ATTEMPT_WITNESS_STAGES,
    _CALIBRATION_ADVISORY_MIN_N,
    _CALIBRATION_AUTOTUNE_MIN_N,
    _CALIBRATION_DEFAULT_THRESHOLD,
    _CALIBRATION_EXPIRY_DAYS,
    _CALIBRATION_IMPROVEMENT_MIN,
    _CALIBRATION_MAX_QUARANTINE_SAMPLES,
    _CALIBRATION_MAX_STEP_DELTA,
    _CALIBRATION_REQUIRED_WINDOWS,
    _CALIBRATION_ROLLBACK_DEGRADATION,
    _CALIBRATION_ROLLBACK_WINDOW,
    _CALIBRATION_THRESHOLD_MAX,
    _CALIBRATION_THRESHOLD_MIN,
    _COLD_RECEIPT_PATTERNS,
    _FAILURE_WITNESS_STAGES,
    _FEAT_FIX_RE,
    _GH_RUN_ID_RE,
    _GIT_TIMEOUT_SECONDS,
    _INACTIVE_SHIFT_STATUSES,
    _INVALID_ASTRA_STATUSES,
    _INVALID_ASTRA_VERDICTS,
    _INVALID_JEV_SOURCES,
    _INVALID_JEV_STATUSES,
    _MANUAL_ROUTING_EVENTS,
    _MERGE_TRAIN_ROLE_RE,
    _OBSERVER_EXPECTED_FILENAME,
    _OBSERVER_WITNESSED_FILENAME,
    _OWNER_LEVEL_PRIORITY,
    _PR_FAILING_CONCLUSIONS,
    _PR_FAILING_STATES,
    _PR_PASSING_CONCLUSIONS,
    _PR_PASSING_STATES,
    _PR_TICKET_RE,
    _PYPROJECT_NAME_RE,
    _PYPROJECT_PROJECT_SECTION_RE,
    _PYPROJECT_VERSION_RE,
    _RADAR_ALERTS_FILENAME,
    _REAL_PATH_HOME,
    _RECEIPT_TS_FIELDS,
    _SEMVER_RE,
    _SHOWCASE_STALE_THRESHOLD,
    _TOPO_CHILD_COUNT_KEYS,
    _TOPO_CHILD_REF_KEYS,
    _TOPO_COORDINATOR_TIERS,
    _TOPO_NON_BUILDER_ROLES,
    _TOPO_TOUCHED_COUNT_KEYS,
    _TOPO_TOUCHED_LIST_KEYS,
    _TOPO_TS_KEYS,
    _TOP_LEVEL_SECTIONS,
    _VALID_ASTRA_VERDICTS,
    _VALID_DONE_AUDIT_STATUSES,
    _VALID_JEV_STATUSES,
    _VALID_PORTABLE_ASTRA_MODES,
    _WARNING_SEVERITIES,
    _append_jsonl_fsync,
    _atomic_write_json_file,
    _config_candidate_paths,
    _count_non_empty_lines,
    _deep_merge_dict,
    _import_sibling_script,
    _is_cold_day1_repo,
    _load_sibling_loader,
    _parse_any_ts,
    _parse_iso_utc,
    _parse_numeric_ts,
    _read_json_object,
    _read_jsonl_objects,
    _resolve_active_gear,
    _resolve_fractalpus_plugin_dir,
    _resolve_home_dir,
    _run_git,
    _safe_int,
    emit_summary,
    get_remediation_hint,
    load_raw_jev_overlay,
)
from fractalpus.vitals.observer import (
    _empty_causal_chain,
    _empty_traffic_counts,
    _normalize_traffic_bucket,
    _observer_key,
    dedup_done_audit_receipts,
    reconcile_observer_events,
    record_eligible_event,
    record_witnessed_event,
)
from fractalpus.vitals.checks_core import (
    _check_backlog_queue,
    _check_borax_stub_audit,
    _check_compiled_code_guards,
    _check_config_keys,
    _check_cul_outcomes,
    _check_jev_live,
    _check_showcase_sync,
    _count_jev_live_receipts,
    _is_receipt_recent,
    _is_valid_jev_routing_row,
)
from fractalpus.vitals.checks_astra import (
    _check_astra_coverage,
    _collect_bounded_dirs,
    _count_astra_receipts,
    _discover_sibling_ops_runs_dirs,
    _has_receipt_timestamp,
    _is_ephemeral_worktree,
    _is_portable_astra_receipt_obj,
    _is_valid_astra_receipt_obj,
    _resolve_extra_astra_dirs,
    _resolve_proportional_effort_state,
)
from fractalpus.vitals.checks_topology import (
    _check_topology_parallelism,
    _classify_topology_artifact,
    _extract_child_count,
    _extract_child_refs,
    _extract_touched_files_count,
    _has_real_leaf_fanout,
    _is_retired_record,
    _is_sniper_record,
    _iter_bounded_json_files,
    _normalize_level,
    _record_cid,
    _record_slot,
    check_topology_parallelism,
)
from fractalpus.vitals.checks_hygiene import (
    _check_organ_activation,
    _check_registry_entry_staleness,
    _collect_enabled_hook_commands,
    _compare_semver,
    _derive_health_state,
    _parse_semver,
    _resolve_repo_version,
    _resolve_wheel_version,
    check_compounding_hooks_unwired,
    check_plugin_version_drift,
    check_registry_worktree_hygiene,
)
from fractalpus.vitals.calibration import (
    _check_jev_calibration,
    _fallback_brier_score,
    _fallback_ece_10bin,
    _import_evolve_calibration,
    _normalize_ece_result,
    _suggest_calibrated_threshold,
    _validate_outcome_label,
    _validate_outcome_probability,
)
from fractalpus.vitals.friction_radar import (
    _classify_pr_checks,
    _compute_lane_last_activity_ts,
    _detect_starvation_blocker_local,
    _emit_durable_bus_alert,
    _extract_pr_last_activity_ts,
    _extract_rollup_nodes,
    _fetch_failed_log_gh,
    _fetch_open_prs_gh,
    _load_ci_failure_triage,
    _load_shift_cards_for_radar,
    _load_train_state,
    _normalize_match_token,
    _resolve_pr_owner_cid,
    _resolve_role_cids,
    run_friction_radar,
)
from fractalpus.vitals.reporting import (
    _append_step_summary,
    _escape_md_cell,
    _has_failing_alarm,
    _parse_board_audit_payload,
    check_board_drift,
    compute_baseline_diff,
    filter_report_warnings,
    format_baseline_diff,
    format_vitals_banner,
    format_vitals_json_summary,
    format_vitals_markdown,
    format_vitals_oneline,
    format_vitals_table,
)
from fractalpus.vitals.runner import (
    run_vitals,
)
from fractalpus.vitals.scoreboard_publisher import (
    publish_scoreboard,
)
from fractalpus.vitals.foom_receipt_compiler import (
    compile_foom_receipt,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="org_vitals.py",
        description="Meta-RSI organizational vitals and anti-dormancy checker.",
    )
    parser.add_argument(
        "--assert-live",
        action="store_true",
        help="Exit 1 if any non-advisory vitals alarm is present.",
    )
    parser.add_argument(
        "--fail-on-alarm",
        action="store_true",
        help="Exit 2 if any vitals alarm is present (0 when healthy).",
    )
    parser.add_argument(
        "--strict-advisory",
        action="store_true",
        help="With --assert-live, also treat advisory findings as failures.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the full structured JSON report to stdout.",
    )
    parser.add_argument(
        "--json-summary",
        action="store_true",
        help="Emit a compact deterministic JSON KPI summary for shift handoffs.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "markdown", "table", "oneline"),
        default=None,
        help="Output format (text, json, markdown, table, or oneline). Defaults to text (or json if --json is set).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Target repository root to inspect (defaults to cwd).",
    )
    parser.add_argument(
        "--config",
        dest="config_path",
        default=None,
        help="Explicit JSON config file path (overrides default overlay search).",
    )
    parser.add_argument(
        "--plugins-dir",
        dest="plugins_dir",
        default=None,
        help="Explicit plugins directory (parent containing fractalpus/ or plugin root); disables fallback to ~/.gemini/config/plugins/fractalpus.",
    )
    parser.add_argument(
        "--only-warnings",
        action="store_true",
        help="Filter displayed output to warning/alarm/error/critical/degraded entries only (does not alter exit-code gates).",
    )
    parser.add_argument(
        "--step-summary",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="Append Markdown vitals summary to PATH (default: GITHUB_STEP_SUMMARY env var; clean no-op if unset/empty).",
    )
    parser.add_argument(
        "--baseline-diff",
        default=None,
        metavar="PATH",
        help="Compare current vitals against a baseline JSON report at PATH.",
    )
    parser.add_argument(
        "--check-board",
        action="store_true",
        help="Run board audit, update .ops/board_audit_cache.json, and report stale/starved drift alarms.",
    )
    parser.add_argument(
        "--friction-radar",
        action="store_true",
        help="Run the 4-class Friction Radar (RED_PR_STALLED, GREEN_PR_STARVED, STALLED_LANE_OR_SNIPER, REPEATED_FAILURE_FAMILY).",
    )
    parser.add_argument(
        "--prs-json",
        default=None,
        metavar="PATH",
        help="Load open PR fixtures from a JSON file (list or {'prs': [...]}) for --friction-radar.",
    )
    parser.add_argument(
        "--friction-live",
        action="store_true",
        help="Fetch open PRs live via `gh pr list` during --friction-radar.",
    )
    parser.add_argument(
        "--no-emit-alerts",
        action="store_true",
        help="Suppress durable bus inbox alert emission during --friction-radar.",
    )
    parser.add_argument(
        "--red-pr-threshold",
        type=float,
        default=120.0,
        help="Age threshold in seconds for RED_PR_STALLED (default: 120.0).",
    )
    parser.add_argument(
        "--green-pr-threshold",
        type=float,
        default=300.0,
        help="Age threshold in seconds for GREEN_PR_STARVED (default: 300.0).",
    )
    parser.add_argument(
        "--lane-stall-threshold",
        type=float,
        default=300.0,
        help="Idle threshold in seconds for STALLED_LANE_OR_SNIPER (default: 300.0).",
    )
    parser.add_argument(
        "--family-threshold",
        type=int,
        default=2,
        help="Minimum recurrence count for REPEATED_FAILURE_FAMILY (default: 2).",
    )
    parser.add_argument(
        "--publish-scoreboard",
        action="store_true",
        help="Regenerate live .ops/SCOREBOARD.md from real .ops/ ledgers.",
    )
    parser.add_argument(
        "--scoreboard-out",
        default=None,
        metavar="PATH",
        help="Override output path for --publish-scoreboard (default: <repo>/.ops/SCOREBOARD.md).",
    )
    parser.add_argument(
        "--compile-foom-receipt",
        action="store_true",
        help="Compile honest FOOM_RECEIPT.md and foom_scorecard.html from real .ops/ ledgers.",
    )
    parser.add_argument(
        "--foom-md-out",
        default=None,
        metavar="PATH",
        help="Override output path for FOOM_RECEIPT.md (default: <repo>/.ops/FOOM_RECEIPT.md).",
    )
    parser.add_argument(
        "--foom-html-out",
        default=None,
        metavar="PATH",
        help="Override output path for foom_scorecard.html (default: <repo>/.ops/foom_scorecard.html).",
    )
    parser.add_argument(
        "--foom-receipt",
        action="append",
        default=None,
        metavar="PATH",
        help="Sealed receipt JSON path to verify fail-closed during --compile-foom-receipt (repeatable).",
    )
    parser.add_argument(
        "--expected-head-sha",
        default=None,
        metavar="SHA",
        help="Expected HEAD SHA for scoreboard metadata and fail-closed FOOM receipt verification.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Exit codes: 0 ok/inspection, 1 --assert-live alarm, 2 --fail-on-alarm or invalid args."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    baseline: dict[str, Any] | None = None
    if args.baseline_diff is not None:
        baseline = _read_json_object(Path(args.baseline_diff))
        if baseline is None:
            print(
                f"org_vitals: error: unable to read baseline JSON object from {args.baseline_diff}",
                file=sys.stderr,
            )
            return 2

    report = run_vitals(
        repo_root=args.repo_root,
        config_path=args.config_path,
        fast_local_only=False,
        plugins_dir=args.plugins_dir,
    )

    if args.publish_scoreboard:
        scoreboard_res = publish_scoreboard(
            repo_root=args.repo_root,
            out_path=args.scoreboard_out,
            head_sha=args.expected_head_sha,
        )
        report["scoreboard"] = scoreboard_res

    if args.compile_foom_receipt:
        try:
            foom_res = compile_foom_receipt(
                repo_root=args.repo_root,
                out_md=args.foom_md_out,
                out_html=args.foom_html_out,
                receipt_paths=args.foom_receipt,
                expected_head_sha=args.expected_head_sha,
            )
        except ValueError as exc:
            print(
                f"org_vitals: error: FOOM receipt compilation rejected: {exc}",
                file=sys.stderr,
            )
            return 2
        report["foom_receipt"] = foom_res

    if args.check_board:
        drift = check_board_drift(args.repo_root or Path.cwd(), run_audit=True)
        report["board_drift"] = drift
        drift_alarms = drift.get("alarms")
        if isinstance(drift_alarms, list) and drift_alarms:
            existing_alarms = report.get("alarms")
            if isinstance(existing_alarms, list):
                existing_alarms.extend(drift_alarms)
            else:
                report["alarms"] = list(drift_alarms)

    if args.friction_radar:
        loaded_prs: list[dict[str, Any]] | None = None
        if args.prs_json is not None:
            prs_path = Path(args.prs_json)
            try:
                raw_prs = json.loads(prs_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, TypeError):
                print(
                    f"org_vitals: error: unable to read PRs JSON from {args.prs_json}",
                    file=sys.stderr,
                )
                return 2
            if isinstance(raw_prs, list):
                loaded_prs = [dict(p) for p in raw_prs if isinstance(p, Mapping)]
            elif isinstance(raw_prs, Mapping) and isinstance(raw_prs.get("prs"), list):
                loaded_prs = [dict(p) for p in raw_prs["prs"] if isinstance(p, Mapping)]
            else:
                print(
                    f"org_vitals: error: expected JSON list or {{'prs': [...]}} in {args.prs_json}",
                    file=sys.stderr,
                )
                return 2
        fetch_live = False if loaded_prs is not None else bool(args.friction_live or not args.prs_json)
        radar = run_friction_radar(
            repo_root=args.repo_root,
            prs=loaded_prs,
            fetch_live_prs=fetch_live,
            emit_alerts=not args.no_emit_alerts,
            red_pr_threshold_s=args.red_pr_threshold,
            green_pr_threshold_s=args.green_pr_threshold,
            lane_stall_threshold_s=args.lane_stall_threshold,
            family_threshold=args.family_threshold,
        )
        report["friction_radar"] = radar
        radar_alarms = radar.get("alarms")
        if isinstance(radar_alarms, list) and radar_alarms:
            existing_alarms = report.get("alarms")
            if isinstance(existing_alarms, list):
                existing_alarms.extend(radar_alarms)
            else:
                report["alarms"] = list(radar_alarms)
        all_alarms = report.get("alarms") if isinstance(report.get("alarms"), list) else []
        report["status"] = "alarm" if all_alarms else "ok"
        hints = dict(report.get("remediation_hints") or {})
        for alarm_item in all_alarms:
            if not isinstance(alarm_item, Mapping):
                continue
            code = str(alarm_item.get("code") or "").strip()
            hint = str(alarm_item.get("remediation") or get_remediation_hint(code)).strip()
            if code and hint and code not in hints:
                hints[code] = hint
        report["remediation_hints"] = dict(sorted(hints.items()))

    baseline_diff = (
        compute_baseline_diff(report, baseline) if baseline is not None else None
    )

    display_report = filter_report_warnings(report) if args.only_warnings else report

    if args.summary:
        if args.json or args.json_summary or args.format == "json":
            summary = dict(format_vitals_json_summary(display_report))
            if baseline_diff is not None:
                summary["baseline_diff"] = baseline_diff
            emit_summary(summary)
        else:
            print(format_vitals_oneline(display_report))
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))
    elif args.json_summary:
        summary = dict(format_vitals_json_summary(display_report))
        if baseline_diff is not None:
            summary["baseline_diff"] = baseline_diff
        print(json.dumps(summary, sort_keys=True))
    else:
        output_format = "json" if args.json else (args.format or "text")
        if output_format == "json":
            payload = dict(display_report)
            if baseline_diff is not None:
                payload["baseline_diff"] = baseline_diff
            print(json.dumps(payload, indent=2, sort_keys=True))
        elif output_format == "markdown":
            print(format_vitals_markdown(display_report))
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))
        elif output_format == "table":
            print(format_vitals_table(display_report))
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))
        elif output_format == "oneline":
            print(format_vitals_oneline(display_report))
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))
        else:
            banner = format_vitals_banner(display_report)
            if banner:
                print(banner)
            else:
                print("META-RSI VITALS: OK (no alarms)")
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))

    if args.step_summary is not None:
        if args.step_summary == "":
            env_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
            summary_path = Path(env_path) if env_path else None
        else:
            summary_path = Path(args.step_summary)
        if summary_path is not None:
            _append_step_summary(summary_path, format_vitals_markdown(display_report))

    if args.fail_on_alarm:
        raw_alarms = report.get("alarms")
        alarm_list = raw_alarms if isinstance(raw_alarms, list) else []
        if len(alarm_list) > 0:
            return 2

    if args.assert_live and _has_failing_alarm(
        report.get("alarms"),
        strict_advisory=bool(args.strict_advisory),
    ):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
