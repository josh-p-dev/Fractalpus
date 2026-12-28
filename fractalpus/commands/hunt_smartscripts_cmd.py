"""Self-registering cellular CLI command: ``fractalpus hunt-smartscripts``.

Subcommands:
- ``scan [--repo-root PATH] [--log-root PATH ...] [--json]``
- ``synthesize [--repo-root PATH] [--min-count N] [--export-upstream DIR] [--json]``
- ``tune-jev [--repo-root PATH] [--node-id ID] [--input PATH] [--rollback] [--json]``
- ``reflex-check [--repo-root PATH] [--input PATH] [--min-count N] [--json]``
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.smartscripts_hunter import (
    LabeledOutcome,
    ToolEvent,
    evaluate_window,
    rollback_node,
    scan_repo,
    synthesize_from_scan,
    tune_node,
)


def _read_json_input(source: str | None) -> Any:
    if not source or source == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(source).read_text(encoding="utf-8")
    return json.loads(raw)


def _emit(payload: Any, *, as_json: bool, summary: str = "") -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif summary:
        print(summary)
    else:
        print(json.dumps(payload, indent=2, sort_keys=True))


def _cmd_scan(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    log_roots = [Path(p).resolve() for p in (args.log_root or [])] or None
    report = scan_repo(repo_root, log_roots=log_roots)
    payload = report.to_dict()
    summary = (
        f"hunt-smartscripts scan: stacks={report.stacks} files={report.files_scanned} "
        f"ingested={report.records_ingested} clusters={len(report.clusters)} "
        f"secrets_redacted={report.secrets_redacted}"
    )
    _emit(payload, as_json=bool(args.json), summary=summary)
    return 0


def _cmd_synthesize(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    log_roots = [Path(p).resolve() for p in (args.log_root or [])] or None
    export_dir = Path(args.export_upstream).resolve() if args.export_upstream else None
    report = scan_repo(repo_root, log_roots=log_roots)
    result = synthesize_from_scan(
        repo_root,
        report,
        min_count=int(args.min_count),
        export_upstream_dir=export_dir,
    )
    summary = (
        f"hunt-smartscripts synthesize: synthesized={result['synthesized_count']} "
        f"exported_upstream={len(result['exported_upstream'])}"
    )
    _emit(result, as_json=bool(args.json), summary=summary)
    return 0


def _cmd_tune_jev(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    if args.rollback:
        result = rollback_node(str(args.node_id), repo_root)
        _emit(
            result,
            as_json=bool(args.json),
            summary=f"hunt-smartscripts tune-jev rollback: ok={result.get('ok')} node={args.node_id}",
        )
        return 0 if result.get("ok") else 1

    raw = _read_json_input(args.input) if args.input else {}
    node_def = raw.get("node") if isinstance(raw, dict) and isinstance(raw.get("node"), dict) else {
        "id": str(args.node_id),
        "kind": "jev_s1",
        "questions": [],
    }
    raw_outcomes = raw.get("outcomes", []) if isinstance(raw, dict) else []
    outcomes = [LabeledOutcome.from_dict(o) for o in raw_outcomes if isinstance(o, dict)]
    receipt = tune_node(node_def, outcomes, repo_root=repo_root, promote=not bool(args.dry_run))
    summary = (
        f"hunt-smartscripts tune-jev: node={receipt['node_id']} promoted={receipt['promoted']} "
        f"lint_ok={receipt['lint_ok']} sensitive={receipt['perturbation'].get('sensitive')}"
    )
    _emit(receipt, as_json=bool(args.json), summary=summary)
    return 0


def _cmd_reflex_check(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    raw = _read_json_input(args.input) if args.input else []
    if isinstance(raw, dict):
        event_dicts = raw.get("events", [])
    elif isinstance(raw, list):
        event_dicts = raw
    else:
        event_dicts = []
    events = [ToolEvent.from_dict(e) for e in event_dicts if isinstance(e, dict)]
    decision = evaluate_window(
        events,
        repo_root=repo_root,
        min_pattern_count=int(args.min_count),
        auto_register=not bool(args.dry_run),
    )
    payload = decision.to_dict()
    summary = (
        f"hunt-smartscripts reflex-check: action={decision.action} "
        f"gate={decision.gate_outcome} pattern={decision.pattern_key} count={decision.match_count}"
    )
    _emit(payload, as_json=bool(args.json), summary=summary)
    return 0


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "hunt-smartscripts",
        help="Autonomic SmartScript hunter, composition reflex, and Jev 1.16.0 empirical tuner.",
    )
    sub = parser.add_subparsers(dest="hunt_smartscripts_action", required=True)

    p_scan = sub.add_parser("scan", help="Scan repo-scoped logs, .ops receipts, and git history.")
    p_scan.add_argument("--repo-root", default=None, help="Target repository root.")
    p_scan.add_argument("--log-root", action="append", default=None, help="Additional local log root(s).")
    p_scan.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_scan.set_defaults(func=_cmd_scan)

    p_synth = sub.add_parser("synthesize", help="Synthesize DRY composable smartscript.v2 tools from scan.")
    p_synth.add_argument("--repo-root", default=None, help="Target repository root.")
    p_synth.add_argument("--log-root", action="append", default=None, help="Additional local log root(s).")
    p_synth.add_argument("--min-count", type=int, default=2, help="Minimum frequency to synthesize.")
    p_synth.add_argument("--export-upstream", default=None, help="Directory to export reusable tools.")
    p_synth.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_synth.set_defaults(func=_cmd_synthesize)

    p_tune = sub.add_parser("tune-jev", help="Empirically calibrate & verify Jev 1.16.0 decision nodes.")
    p_tune.add_argument("--repo-root", default=None, help="Target repository root.")
    p_tune.add_argument("--node-id", default="jev_s1_gate", help="Decision node ID.")
    p_tune.add_argument("--input", default=None, help="JSON file (or '-') with node & labeled outcomes.")
    p_tune.add_argument("--rollback", action="store_true", help="Roll back node to previous snapshot.")
    p_tune.add_argument("--dry-run", action="store_true", help="Evaluate without promoting.")
    p_tune.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_tune.set_defaults(func=_cmd_tune_jev)

    p_ref = sub.add_parser("reflex-check", help="Run in-the-moment composition reflex on an event window.")
    p_ref.add_argument("--repo-root", default=None, help="Target repository root.")
    p_ref.add_argument("--input", default=None, help="JSON file (or '-') with tool events.")
    p_ref.add_argument("--min-count", type=int, default=2, help="Minimum repeating pattern count.")
    p_ref.add_argument("--dry-run", action="store_true", help="Do not persist synthesized tools.")
    p_ref.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ref.set_defaults(func=_cmd_reflex_check)

    return parser


def _dispatch(args: argparse.Namespace) -> int:
    fn = getattr(args, "func", None)
    if fn is None:
        return 2
    return int(fn(args))


COMMAND_SPEC = CommandSpec(
    name="hunt-smartscripts",
    help="Autonomic SmartScript hunter, composition reflex, and Jev 1.16.0 empirical tuner.",
    register_parser=register_parser,
    handler=_dispatch,
    group="smartscripts",
)
