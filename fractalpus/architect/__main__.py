"""CLI entrypoint for ``python -m fractalpus.architect``."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from .contention_radar import format_scan_summary, scan_contention
from .strangler_planner import (
    format_plan_markdown,
    modularize_repo,
    plan_strangler_split,
)
from .wave_compiler import compile_parallel_wave, format_wave_compile_summary
from .wave_partitioner import format_partition_summary, partition_epic_wave


def _build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog or "fractalpus architect",
        description="Polyglot contention radar and strangler modularization planner.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    scan_parser = subparsers.add_parser(
        "scan",
        help="Scan a repository for hot contention files.",
    )
    scan_parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Optional path to the repository to scan (defaults to --repo or .).",
    )
    scan_parser.add_argument(
        "--repo",
        default=None,
        help="Path to the repository (default: .).",
    )
    scan_parser.add_argument(
        "--top-n",
        type=int,
        default=10,
        help="Maximum number of contention targets to report (default: 10).",
    )
    scan_parser.add_argument(
        "--max-commits",
        type=int,
        default=200,
        help="Maximum number of recent commits to analyze (default: 200).",
    )
    scan_parser.add_argument(
        "--include-tests",
        action="store_true",
        help="Include test files in contention scan results.",
    )
    scan_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output to stdout.",
    )

    plan_parser = subparsers.add_parser(
        "plan",
        help="Generate a strangler split plan for a target file.",
    )
    plan_parser.add_argument(
        "target_file",
        nargs="?",
        default=None,
        help="Target file path to analyze (defaults to top contention lock).",
    )
    plan_parser.add_argument(
        "--repo",
        default=".",
        help="Path to the repository (default: .).",
    )
    plan_parser.add_argument(
        "--cells-dir",
        default=None,
        help="Optional directory for generated cell modules.",
    )
    plan_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output to stdout.",
    )

    mod_parser = subparsers.add_parser(
        "modularize",
        help="Plan or apply strangler modularization across repository targets.",
    )
    mod_parser.add_argument(
        "--repo",
        default=".",
        help="Path to the repository (default: .).",
    )
    mod_parser.add_argument(
        "--target",
        action="append",
        default=None,
        help="Target file to modularize (repeatable).",
    )
    mod_parser.add_argument(
        "--top-n",
        type=int,
        default=3,
        help="Number of top targets to modularize when --target is omitted (default: 3).",
    )
    mod_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying files (default unless --apply is set).",
    )
    mod_parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply modularization changes instead of running in dry-run mode.",
    )
    mod_parser.add_argument(
        "--verify-cmd",
        default=None,
        help="Optional verification command to run after applying changes.",
    )
    mod_parser.add_argument(
        "--backup-dir",
        default=None,
        help="Optional directory for backing up modified files.",
    )
    mod_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output to stdout.",
    )

    part_parser = subparsers.add_parser(
        "partition",
        help="Partition a repository or file list into provably disjoint parallel lanes.",
    )
    part_parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Optional path to the repository to partition (defaults to --repo or .).",
    )
    part_parser.add_argument(
        "--repo",
        default=None,
        help="Path to the repository (default: .).",
    )
    part_parser.add_argument(
        "--target-file",
        action="append",
        default=None,
        help="Target file to include in the partition (repeatable).",
    )
    part_parser.add_argument(
        "--epic-issue",
        default=None,
        help="Optional epic issue number or identifier.",
    )
    part_parser.add_argument(
        "--parent-cid",
        default="",
        help="Optional parent conversation ID.",
    )
    part_parser.add_argument(
        "--min-epic-files",
        type=int,
        default=15,
        help="File threshold to classify the wave as an epic wave (default: 15).",
    )
    part_parser.add_argument(
        "--include-tests",
        action="store_true",
        help="Include test files when discovering repository files.",
    )
    part_parser.add_argument(
        "--max-commits",
        type=int,
        default=200,
        help="Maximum number of recent commits for co-modification analysis (default: 200).",
    )
    part_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output to stdout.",
    )

    wave_parser = subparsers.add_parser(
        "wave-compile",
        help="Compile a repository or file list into a parallel wave plan, board plan, and bus manifest.",
    )
    wave_parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Optional path to the repository to compile (defaults to --repo or .).",
    )
    wave_parser.add_argument(
        "--repo",
        default=None,
        help="Path to the repository (default: .).",
    )
    wave_parser.add_argument(
        "--epic",
        "--epic-description",
        dest="epic_description",
        default="",
        help="Optional epic description for the compiled wave.",
    )
    wave_parser.add_argument(
        "--target-file",
        action="append",
        default=None,
        help="Target file to include in the wave compilation (repeatable).",
    )
    wave_parser.add_argument(
        "--epic-issue",
        default=None,
        help="Optional epic issue number or identifier.",
    )
    wave_parser.add_argument(
        "--parent-cid",
        default="",
        help="Optional parent conversation ID.",
    )
    wave_parser.add_argument(
        "--granularity",
        choices=("micro", "cluster"),
        default="micro",
        help="Lane partitioning granularity (default: micro).",
    )
    wave_parser.add_argument(
        "--hot-loc",
        type=int,
        default=1500,
        help="LOC threshold for hot-lock strangler pre-pass (default: 1500).",
    )
    wave_parser.add_argument(
        "--budget-tokens",
        type=int,
        default=None,
        help="Optional token budget for wave compilation.",
    )
    wave_parser.add_argument(
        "--output-dir",
        default=None,
        help="Optional directory to write compiled wave artifacts.",
    )
    wave_parser.add_argument(
        "--board-plan-out",
        default=None,
        help="Optional file path to write board_apply_plan JSON.",
    )
    wave_parser.add_argument(
        "--bus-manifest-out",
        default=None,
        help="Optional file path to write bus_launch_manifest JSON.",
    )
    wave_parser.add_argument(
        "--briefs-dir",
        default=None,
        help="Optional directory to write per-lane worker briefs.",
    )
    wave_parser.add_argument(
        "--include-tests",
        action="store_true",
        help="Include test files when discovering repository files.",
    )
    wave_parser.add_argument(
        "--max-commits",
        type=int,
        default=200,
        help="Maximum number of recent commits for co-modification analysis (default: 200).",
    )
    wave_parser.add_argument(
        "--no-ledger",
        action="store_true",
        help="Disable emitting a ledger entry for this wave compilation.",
    )
    wave_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output to stdout.",
    )

    return parser


def _format_modularize_summary(result: dict[str, Any]) -> str:
    ok = result.get("ok", True)
    dry_run = result.get("dry_run", True)
    mode = "dry-run" if dry_run else "apply"
    status = "OK" if ok else "BLOCKED/FAILED"
    lines = [f"Modularize ({mode}): {status}"]

    reason = result.get("error") or result.get("reason") or result.get("message")
    if reason:
        lines.append(f"Reason: {reason}")

    targets = result.get("targets") or result.get("plans") or result.get("results")
    if isinstance(targets, list):
        lines.append(f"Targets: {len(targets)}")
        for item in targets:
            if isinstance(item, dict):
                name = item.get("target") or item.get("target_file") or item.get("path") or str(item)
                item_status = item.get("status")
                lines.append(f"  - {name}" + (f" ({item_status})" if item_status else ""))
            else:
                lines.append(f"  - {item}")

    return "\n".join(lines)


def _write_json_atomic(path_str: str, payload: Any) -> None:
    target = Path(path_str)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _emit_error(message: str, use_json: bool) -> int:
    if use_json:
        print(json.dumps({"ok": False, "error": message}, indent=2))
    else:
        print(message, file=sys.stderr)
    return 2


def main(argv: list[str] | None = None, prog: str | None = None) -> int:
    parser = _build_parser(prog=prog)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        return 0 if code == 0 else 2

    use_json = bool(getattr(args, "json", False))

    try:
        if args.command == "scan":
            repo_path = args.repo if args.repo is not None else (args.target or ".")
            result = scan_contention(
                repo_path=repo_path,
                top_n=args.top_n,
                max_commits=args.max_commits,
                exclude_tests=not args.include_tests,
            )
            if use_json:
                print(json.dumps(result, indent=2))
            else:
                print(format_scan_summary(result))
            return 0 if (not isinstance(result, dict) or result.get("ok", True)) else 2

        if args.command == "plan":
            target_file = args.target_file
            if not target_file:
                scan_result = scan_contention(repo_path=args.repo, top_n=1)
                top_locks = scan_result.get("top_locks") or [] if isinstance(scan_result, dict) else []
                if not top_locks:
                    return _emit_error("No source files found to plan.", use_json)
                target_file = top_locks[0]["path"]
            result = plan_strangler_split(
                target_file,
                repo_path=args.repo,
                cells_dir=args.cells_dir,
            )
            if use_json:
                print(json.dumps(result, indent=2))
            else:
                print(format_plan_markdown(result))
            return 0 if (not isinstance(result, dict) or result.get("ok", True)) else 2

        if args.command == "modularize":
            dry_run = True if args.dry_run or not args.apply else False
            result = modularize_repo(
                repo_path=args.repo,
                targets=args.target or None,
                dry_run=dry_run,
                top_n=args.top_n,
                verify_cmd=args.verify_cmd,
                backup_dir=args.backup_dir,
            )
            if use_json:
                print(json.dumps(result, indent=2))
            else:
                print(_format_modularize_summary(result))
            return 0 if (not isinstance(result, dict) or result.get("ok", True)) else 2

        if args.command == "partition":
            repo_path = args.repo if args.repo is not None else (args.target or ".")
            epic_issue: int | str | None = args.epic_issue
            if isinstance(epic_issue, str) and epic_issue.strip().isdigit():
                epic_issue = int(epic_issue.strip())
            result = partition_epic_wave(
                repo_root=repo_path,
                target_files=args.target_file or None,
                epic_issue=epic_issue,
                parent_cid=args.parent_cid,
                min_epic_files=args.min_epic_files,
                include_tests=bool(args.include_tests),
                max_commits=args.max_commits,
            )
            if use_json:
                print(json.dumps(result, indent=2))
            else:
                print(format_partition_summary(result))
            return 0 if (not isinstance(result, dict) or result.get("disjoint_verified", True)) else 2

        if args.command == "wave-compile":
            repo_path = args.repo if args.repo is not None else (args.target or ".")
            result = compile_parallel_wave(
                repo_path,
                epic_description=args.epic_description,
                target_files=args.target_file,
                epic_issue=args.epic_issue,
                parent_cid=args.parent_cid,
                granularity=args.granularity,
                hot_lock_loc_threshold=args.hot_loc,
                budget_tokens=args.budget_tokens,
                output_dir=args.output_dir,
                briefs_dir=args.briefs_dir,
                include_tests=args.include_tests,
                max_commits=args.max_commits,
                emit_ledger=not args.no_ledger,
            )
            if args.board_plan_out:
                _write_json_atomic(args.board_plan_out, result["board_apply_plan"])
            if args.bus_manifest_out:
                _write_json_atomic(args.bus_manifest_out, result["bus_launch_manifest"])
            if use_json:
                print(json.dumps(result, indent=2))
            else:
                print(format_wave_compile_summary(result))
            return 0 if result.get("ok", True) else 2

        return _emit_error(f"Unknown command: {args.command}", use_json)
    except (FileNotFoundError, ValueError, OSError, RuntimeError) as exc:
        return _emit_error(str(exc), use_json)
    except Exception as exc:  # noqa: BLE001
        return _emit_error(str(exc), use_json)


if __name__ == "__main__":
    raise SystemExit(main())
