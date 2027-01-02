"""CLI argument parsing, notify command validation, and entrypoint dispatch."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

from ci_router_cells import selector, wave_state
from fractalpus.strangler_cells.ci_router_helpers import (
    classify_ci_failure,
    filter_failures_only,
    format_benchmark_triage_summary,
    format_select_tests_github_summary,
    format_select_tests_summary,
    format_triage_log_summary,
    format_wave_summary,
    run_benchmark_triage,
)

_SHELL_METACHAR_TOKENS = (";", "&&", "||", "|", ">", "<", "`", "$(")


def _parse_pr_arg(raw: str) -> dict[str, Any]:
    """Parse ``<pr>:<owner_l1>`` or ``<pr>:<branch>:<owner_l1>`` CLI argument."""
    parts = raw.split(":")
    if len(parts) == 2:
        return {"number": int(parts[0]), "owner_l1": parts[1]}
    if len(parts) == 3:
        return {"number": int(parts[0]), "branch": parts[1], "owner_l1": parts[2]}
    raise argparse.ArgumentTypeError(f"Invalid --pr value {raw!r}; expected pr:owner_l1 or pr:branch:owner_l1")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic CI router for wave PRs.")
    parser.add_argument("--manifest", type=Path, help="Path to JSON wave manifest.")
    parser.add_argument("--wave", default="default-wave", help="Wave identifier when not using --manifest.")
    parser.add_argument(
        "--pr",
        action="append",
        type=_parse_pr_arg,
        default=[],
        help="PR mapping as <number>:<owner_l1> or <number>:<branch>:<owner_l1>.",
    )
    parser.add_argument("--repo", help="Optional owner/repo slug passed to gh.")
    parser.add_argument("--state", type=Path, help="Optional JSON file to persist strike counts.")
    parser.add_argument(
        "--timeout",
        type=int,
        default=wave_state.DEFAULT_GH_TIMEOUT_SECONDS,
        help=f"Subprocess timeout in seconds for gh calls (default: {wave_state.DEFAULT_GH_TIMEOUT_SECONDS}).",
    )
    parser.add_argument("--notify-cmd", help="Optional command to invoke with JSON payload on stdin.")
    parser.add_argument("--select-tests", action="store_true", help="Run diff-impact test selector and exit.")
    parser.add_argument(
        "--direct-pr",
        action="store_true",
        help="With --select-tests, select only direct PR test matches with zero transitive AST fan-out and shard_count=1.",
    )
    parser.add_argument("--base", help="Base git ref for --select-tests.")
    parser.add_argument("--head", default="HEAD", help="Head git ref for --select-tests (default: HEAD).")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path("."),
        help="Repository root for --select-tests (default: current directory).",
    )
    parser.add_argument(
        "--changed-files",
        nargs="*",
        help="Explicit list of changed repo-relative paths for --select-tests.",
    )
    parser.add_argument(
        "--github-output",
        type=Path,
        help="Optional GitHub Actions output file to append ci_path, full_matrix_required, native_interop_required, pytest_targets, shard_count, shard_matrix, and selected_test_count.",
    )
    parser.add_argument(
        "--github-summary",
        action="store_true",
        help="Append a Markdown CI routing summary table to GITHUB_STEP_SUMMARY when set.",
    )
    parser.add_argument(
        "--triage-log",
        help="Path to raw CI failure log file (or '-' for stdin) to classify and exit.",
    )
    parser.add_argument(
        "--benchmark-triage",
        action="store_true",
        help="Run deterministic multi-category CI triage benchmark and exit.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Print a compact plain-text routing summary instead of full JSON.",
    )
    parser.add_argument(
        "--failures-only",
        action="store_true",
        help="Filter PR results to only failing and pending checks.",
    )
    return parser


def _parse_notify_cmd(raw_cmd: str) -> list[str]:
    """Parse --notify-cmd safely without a shell, rejecting shell metacharacters."""
    if not raw_cmd or not raw_cmd.strip():
        raise ValueError("--notify-cmd must not be empty.")
    for token in _SHELL_METACHAR_TOKENS:
        if token in raw_cmd:
            raise ValueError(f"--notify-cmd rejects shell metacharacter {token!r}.")
    parts = shlex.split(raw_cmd, posix=(os.name != "nt"))
    if os.name == "nt":
        cleaned: list[str] = []
        for part in parts:
            if len(part) >= 2 and part[0] == part[-1] and part[0] in ("'", '"'):
                cleaned.append(part[1:-1])
            else:
                cleaned.append(part)
        parts = cleaned
    if not parts:
        raise ValueError("--notify-cmd must contain an executable.")
    return parts


def main(argv: list[str] | None = None, *, _facade: Any = None) -> int:
    def _attr(name: str, default: Any) -> Any:
        return getattr(_facade, name, default) if _facade is not None else default

    _build_parser = _attr("build_parser", build_parser)
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.benchmark_triage:
        summary = _attr("run_benchmark_triage", run_benchmark_triage)()
        if args.summary:
            print(_attr("format_benchmark_triage_summary", format_benchmark_triage_summary)(summary))
        else:
            print(json.dumps(summary, indent=2))
        return 0 if summary["passed"] else 1

    if args.triage_log is not None:
        if args.triage_log == "-":
            raw_log = sys.stdin.read()
        else:
            raw_log = Path(args.triage_log).read_text(encoding="utf-8")
        triage = _attr("classify_ci_failure", classify_ci_failure)(raw_log)
        if args.summary:
            print(_attr("format_triage_log_summary", format_triage_log_summary)(triage))
        else:
            print(json.dumps(triage, indent=2))
        return 0

    if args.select_tests:
        if args.changed_files is not None:
            changed = list(args.changed_files)
        else:
            if not args.base:
                parser.error("--select-tests requires --base <ref> when --changed-files is not provided.")
            changed = _attr("_git_changed_files", selector._git_changed_files)(
                args.repo_root, args.base, args.head, timeout=args.timeout
            )

        if args.direct_pr:
            result = _attr("select_direct_pr_targets", selector.select_direct_pr_targets)(
                args.repo_root, changed
            )
        else:
            result = _attr("select_impacted_tests", selector.select_impacted_tests)(
                args.repo_root,
                changed,
                base_ref=args.base,
                head_ref=args.head,
            )
        if args.summary:
            print(_attr("format_select_tests_summary", format_select_tests_summary)(result))
        else:
            print(json.dumps(result, indent=2))

        if args.github_output is not None:
            args.github_output.parent.mkdir(parents=True, exist_ok=True)
            with args.github_output.open("a", encoding="utf-8") as fh:
                fh.write(f"ci_path={result['ci_path']}\n")
                fh.write(f"full_matrix_required={'true' if result['full_matrix_required'] else 'false'}\n")
                fh.write(f"native_interop_required={'true' if result.get('native_interop_required') else 'false'}\n")
                fh.write(f"packaging_changed={'true' if result.get('packaging_changed') else 'false'}\n")
                if result["ci_path"] == "docs_only":
                    fh.write("pytest_targets=docs_only\n")
                else:
                    fh.write(f"pytest_targets={' '.join(result['pytest_targets'])}\n")
                fh.write(f"shard_count={result['shard_count']}\n")
                fh.write(f"shard_matrix={result['shard_matrix']}\n")
                fh.write(f"selected_test_count={result['selected_test_count']}\n")
                if args.direct_pr:
                    fh.write(f"smoke_imports={' '.join(result.get('smoke_imports') or [])}\n")

        if args.github_summary:
            summary_path_raw = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
            if summary_path_raw:
                summary_path = Path(summary_path_raw)
                summary_path.parent.mkdir(parents=True, exist_ok=True)
                with summary_path.open("a", encoding="utf-8") as fh:
                    fh.write(
                        _attr("format_select_tests_github_summary", format_select_tests_github_summary)(
                            result
                        )
                    )

        return 0

    if args.manifest:
        manifest = _attr("load_manifest", wave_state.load_manifest)(args.manifest)
    else:
        manifest = {"wave": args.wave, "prs": args.pr}

    if not manifest.get("prs"):
        parser.error("Provide --manifest with PR entries or at least one --pr mapping.")

    state = _attr("load_state", wave_state.load_state)(args.state)
    report = _attr("route_wave_ci", wave_state.route_wave_ci)(
        manifest, state, repo=args.repo, timeout=args.timeout
    )
    _attr("save_state", wave_state.save_state)(args.state, state)

    if args.failures_only:
        report = _attr("filter_failures_only", filter_failures_only)(report)

    payload = json.dumps(report, indent=2)
    if args.summary:
        print(_attr("format_wave_summary", format_wave_summary)(report))
    else:
        print(payload)

    if args.notify_cmd and (report["l1_routes"] or report["l0_wakes"]):
        cmd_argv = _attr("_parse_notify_cmd", _parse_notify_cmd)(args.notify_cmd)
        subprocess.run(
            cmd_argv,
            shell=False,
            input=payload,
            text=True,
            timeout=args.timeout,
            check=False,
        )

    return 0
