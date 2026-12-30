"""Cellular CLI command: ``fractalpus contradiction-scan`` (#3272).

Exposes ``fractalpus contradiction-scan run|status [--json]`` backed by
``fractalpus.consolidation.contradiction_detector``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.consolidation.contradiction_detector import (
    DEFAULT_REPORT_RELPATH,
    DEFAULT_SURFACES,
    detect_contradictions,
    get_contradiction_scan_status,
    load_candidates_from_file,
    save_contradiction_report,
)


def _cmd_run(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    candidates: list[Any] = list(args.candidate or [])
    for cand_file in args.candidate_file or []:
        try:
            candidates.extend(load_candidates_from_file(cand_file, repo_root=repo_root))
        except OSError as exc:
            if args.json:
                print(json.dumps({"ok": False, "error": f"failed to read candidate file {cand_file}: {exc}"}, indent=2))
            else:
                print(f"error: failed to read candidate file {cand_file}: {exc}", file=sys.stderr)
            return 1

    surfaces = tuple(args.surface) if args.surface else DEFAULT_SURFACES
    try:
        report = detect_contradictions(
            candidates,
            repo_root=repo_root,
            surfaces=surfaces,
            mode=args.mode,
            stage_timeout_s=float(getattr(args, "stage_timeout", 30.0)),
            call_timeout_s=float(getattr(args, "call_timeout", 10.0)),
            heartbeat_interval_s=float(getattr(args, "heartbeat_interval", 5.0)),
            progress_stream=sys.stderr,
        )
    except ValueError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    out_path: Path | None = None
    if not args.no_write:
        target = Path(args.out) if args.out else (repo_root / DEFAULT_REPORT_RELPATH)
        out_path = save_contradiction_report(report, target)

    payload = report.to_dict()
    if out_path is not None:
        payload["report_path"] = str(out_path)

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        s = report.summary
        print(
            f"{report.schema_version} mode={report.judge_mode} "
            f"indexed={report.beliefs_indexed} candidates={report.candidates_evaluated} "
            f"direct={s.get('direct_contradiction', 0)} "
            f"partial={s.get('partial_scope_conflict', 0)} "
            f"compatible={s.get('compatible_refinement', 0)}"
        )
        for pair in report.conflicts:
            print(
                f"  [{pair.classification}] {pair.candidate_anchor} vs {pair.existing_anchor} "
                f"-> {pair.recommended_action} ({pair.reason})"
            )
        if out_path is not None:
            print(f"  report: {out_path}")

    if args.fail_on_contradiction and report.summary.get("direct_contradiction", 0) > 0:
        return 1
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    status = get_contradiction_scan_status(args.repo_root, report_path=args.report)
    if args.json:
        print(json.dumps(status, indent=2))
    else:
        if not status.get("ok"):
            print(f"error: {status.get('error')}", file=sys.stderr)
            return 1
        if not status.get("has_report"):
            print(f"no contradiction report found at {status['report_path']}")
        else:
            s = status.get("summary") or {}
            print(
                f"{status.get('schema_version')} generated_at={status.get('generated_at')} "
                f"mode={status.get('judge_mode')} indexed={status.get('beliefs_indexed', 0)} "
                f"direct={s.get('direct_contradiction', 0)} "
                f"partial={s.get('partial_scope_conflict', 0)} "
                f"compatible={s.get('compatible_refinement', 0)} "
                f"path={status['report_path']}"
            )
    return 0 if status.get("ok") else 1


def cmd_contradiction_scan(args: argparse.Namespace) -> int:
    handler = getattr(args, "contradiction_scan_handler", None)
    if handler is None:
        print("usage: fractalpus contradiction-scan {run,status} [--json]", file=sys.stderr)
        return 2
    return int(handler(args))


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "contradiction-scan",
        help="Detect semantic contradictions between candidate invariants and active beliefs/policies",
    )
    parser.set_defaults(func=cmd_contradiction_scan)
    sub = parser.add_subparsers(dest="contradiction_scan_subcommand", metavar="<subcommand>")

    p_run = sub.add_parser("run", help="Run a semantic contradiction scan across indexed repo surfaces")
    p_run.add_argument("--repo-root", default=".", help="Repository root to scan (default: .)")
    p_run.add_argument(
        "--candidate",
        action="append",
        default=[],
        help="Inline candidate invariant/belief statement (repeatable)",
    )
    p_run.add_argument(
        "--candidate-file",
        action="append",
        default=[],
        help="Path to markdown or JSON file containing candidate invariants (repeatable)",
    )
    p_run.add_argument(
        "--surface",
        action="append",
        default=[],
        help="Repo surface path to index (repeatable; default: .ops, AGENTS.md, pcp, skills)",
    )
    p_run.add_argument(
        "--mode",
        default="auto",
        choices=("auto", "offline", "live"),
        help="Judgment mode: auto (default), offline, or live",
    )
    p_run.add_argument(
        "--stage-timeout",
        type=float,
        default=30.0,
        help="Max wall-clock seconds per remote stage before graceful S0 fallback (default: 30.0)",
    )
    p_run.add_argument(
        "--call-timeout",
        type=float,
        default=10.0,
        help="Max wall-clock seconds per individual S1/S2 call (default: 10.0)",
    )
    p_run.add_argument(
        "--heartbeat-interval",
        type=float,
        default=5.0,
        help="Seconds between stderr progress heartbeats (default: 5.0)",
    )
    p_run.add_argument("--out", default=None, help="Output report path (default: .ops/contradiction_report.json)")
    p_run.add_argument("--no-write", action="store_true", help="Do not persist the JSON report")
    p_run.add_argument(
        "--fail-on-contradiction",
        action="store_true",
        help="Exit with code 1 when direct_contradiction pairs are detected",
    )
    p_run.add_argument("--json", action="store_true", help="Emit JSON output")
    p_run.set_defaults(contradiction_scan_handler=_cmd_run)

    p_status = sub.add_parser("status", help="Inspect the latest persisted contradiction scan report")
    p_status.add_argument("--repo-root", default=".", help="Repository root (default: .)")
    p_status.add_argument("--report", default=None, help="Explicit report JSON path")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output")
    p_status.set_defaults(contradiction_scan_handler=_cmd_status)

    return parser


COMMAND_SPEC = CommandSpec(
    name="contradiction-scan",
    help="Detect semantic contradictions between candidate invariants and active beliefs/policies",
    register_parser=register_parser,
    handler=cmd_contradiction_scan,
    group="consolidation",
)
