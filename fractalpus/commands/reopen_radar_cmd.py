"""Cellular CLI command: ``fractalpus reopen-radar``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec

_UNIFIED_HELP = """\
usage: fractalpus reopen-radar <subcommand> [options]

Autonomic Graveyard-of-Impractical-Ideas trigger engine.

subcommands:
  status      Show Reopen Radar store summary and counts.
  list        List registered dormant/reopened hypotheses.
  register    Register a deferred hypothesis with quantitative reopen triggers.
  evaluate    Evaluate dormant hypotheses against live repo telemetry.
  challenges  List structured wave-planning challenges for reopened ideas.
  reopen      Manually reopen a hypothesis for trial with a receipt.

Run `fractalpus reopen-radar <subcommand> --help` for subcommand options.
"""

_COMMAND_HELP = "Manage dormant hypotheses and autonomic reopen triggers."


class _ReopenRadarParser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # type: ignore[override]
        usage = self.format_usage()
        sys.stderr.write(f"{usage}{self.prog}: error: {message}\n")
        raise SystemExit(2)


def _coerce_threshold(raw: str) -> Any:
    lowered = raw.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    try:
        if "." in raw:
            return float(raw)
        return int(raw)
    except ValueError:
        try:
            return float(raw)
        except ValueError:
            return raw


def _parse_condition(spec: str) -> dict[str, Any]:
    """Parse ``METRIC:OP:VALUE`` into a TriggerCondition dict."""
    from fractalpus.reopen_radar import TriggerCondition

    parts = spec.split(":", 2)
    if len(parts) != 3:
        raise ValueError(
            f"Invalid --condition {spec!r}; expected METRIC:OP:VALUE "
            "(e.g. 'hook_latency_ms:<=:10')."
        )
    metric_key, operator, raw_value = (p.strip() for p in parts)
    cond = TriggerCondition(
        metric_key=metric_key,
        operator=operator,
        threshold=_coerce_threshold(raw_value),
    )
    return cond.to_dict()


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    action = payload.get("action", "reopen-radar")
    print(f"reopen-radar {action}: ok={payload.get('ok')} status={payload.get('status', 'ok')}")
    if "total_count" in payload:
        print(
            f"  total={payload.get('total_count')} "
            f"dormant={payload.get('dormant_count', payload.get('open_count', 0))} "
            f"reopened={payload.get('reopened_count', 0)}"
        )
    if action == "evaluate":
        print(
            f"  checked={payload.get('dormant_checked', 0)} "
            f"reopened={payload.get('reopened_count', 0)} "
            f"dry_run={payload.get('dry_run', False)}"
        )
    if action == "challenges":
        for ch in payload.get("challenges") or []:
            print(f"  - [{ch.get('severity')}] {ch.get('hypothesis_id')}: {ch.get('title')}")
    elif action == "list":
        for hyp in payload.get("hypotheses") or []:
            print(f"  - [{hyp.get('status')}] {hyp.get('hypothesis_id')}: {hyp.get('title')}")
    elif action == "status":
        from fractalpus.reopen_radar.autonomic_feedback import AutonomicFeedbackReport

        print(f"  autonomic_feedback={AutonomicFeedbackReport.__name__}")


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    from fractalpus.reopen_radar import DEFAULT_STORE_REL

    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory (default: current directory).",
    )
    parser.add_argument(
        "--store",
        default=DEFAULT_STORE_REL,
        help=f"Path to JSONL store (default: {DEFAULT_STORE_REL}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )


def _handle_status(argv: list[str]) -> int:
    from fractalpus.reopen_radar import status as api_status

    parser = _ReopenRadarParser(prog="fractalpus reopen-radar status")
    _add_common_args(parser)
    args = parser.parse_args(argv)
    payload = api_status(Path(args.repo_root), store_path=args.store)
    _emit(payload, args.json)
    return 0


def _handle_list(argv: list[str]) -> int:
    from fractalpus.reopen_radar import list_hypotheses as api_list

    parser = _ReopenRadarParser(prog="fractalpus reopen-radar list")
    _add_common_args(parser)
    parser.add_argument("--status", default=None, help="Filter by status.")
    args = parser.parse_args(argv)
    payload = api_list(Path(args.repo_root), store_path=args.store, status_filter=args.status)
    _emit(payload, args.json)
    return 0


def _handle_challenges(argv: list[str]) -> int:
    from fractalpus.reopen_radar import challenges as api_challenges

    parser = _ReopenRadarParser(prog="fractalpus reopen-radar challenges")
    _add_common_args(parser)
    args = parser.parse_args(argv)
    payload = api_challenges(Path(args.repo_root), store_path=args.store)
    _emit(payload, args.json)
    return 0


def _handle_register(argv: list[str]) -> int:
    from fractalpus.reopen_radar import register as api_register

    parser = _ReopenRadarParser(prog="fractalpus reopen-radar register")
    _add_common_args(parser)
    parser.add_argument("--id", dest="hypothesis_id", required=True, help="Hypothesis ID.")
    parser.add_argument("--title", default=None, help="Human-readable title.")
    parser.add_argument("--description", default="", help="Hypothesis description.")
    parser.add_argument(
        "--condition",
        dest="conditions",
        action="append",
        default=[],
        help="Trigger condition in METRIC:OP:VALUE form (repeatable).",
    )
    parser.add_argument(
        "--match",
        dest="match_mode",
        choices=("all", "any"),
        default="all",
        help="Condition match mode (default: all).",
    )
    parser.add_argument("--tag", dest="tags", action="append", default=[], help="Tag (repeatable).")
    parser.add_argument(
        "--glob",
        dest="globs",
        action="append",
        default=[],
        help="Affected glob pattern (repeatable).",
    )
    parser.add_argument("--reason", dest="reason_deferred", default="", help="Why deferred.")
    parser.add_argument(
        "--action",
        dest="proposed_wave_action",
        default="",
        help="Recommended wave action when reopened.",
    )
    parser.add_argument("--expiry-utc", default=None, help="Optional ISO-8601 expiry timestamp.")
    args = parser.parse_args(argv)
    parsed_conditions = [_parse_condition(c) for c in args.conditions]
    payload = api_register(
        Path(args.repo_root),
        store_path=args.store,
        hypothesis_id=args.hypothesis_id,
        title=args.title,
        description=args.description,
        conditions=parsed_conditions,
        match_mode=args.match_mode,
        tags=args.tags,
        affected_globs=args.globs,
        reason_deferred=args.reason_deferred,
        proposed_wave_action=args.proposed_wave_action,
        expiry_utc=args.expiry_utc,
    )
    _emit(payload, args.json)
    return 0


def _handle_evaluate(argv: list[str]) -> int:
    from fractalpus.reopen_radar import evaluate as api_evaluate

    parser = _ReopenRadarParser(prog="fractalpus reopen-radar evaluate")
    _add_common_args(parser)
    parser.add_argument(
        "--metrics-json",
        default=None,
        help="Optional JSON object overriding telemetry metrics.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate without persisting state transitions.",
    )
    args = parser.parse_args(argv)
    overrides: dict[str, Any] | None = None
    if args.metrics_json:
        loaded = json.loads(args.metrics_json)
        if not isinstance(loaded, dict):
            raise ValueError("--metrics-json must decode to a JSON object.")
        overrides = loaded
    payload = api_evaluate(
        Path(args.repo_root),
        store_path=args.store,
        metrics=overrides,
        dry_run=args.dry_run,
    )
    _emit(payload, args.json)
    return 0


def _handle_reopen(argv: list[str]) -> int:
    from fractalpus.reopen_radar import reopen as api_reopen

    parser = _ReopenRadarParser(prog="fractalpus reopen-radar reopen")
    _add_common_args(parser)
    parser.add_argument("--id", dest="hypothesis_id", required=True, help="Hypothesis ID.")
    parser.add_argument("--reason", default="", help="Reason for reopening.")
    args = parser.parse_args(argv)
    payload = api_reopen(
        Path(args.repo_root),
        store_path=args.store,
        hypothesis_id=args.hypothesis_id,
        reason=args.reason,
    )
    _emit(payload, args.json)
    return 0


_SUBCOMMAND_HANDLERS = {
    "status": _handle_status,
    "list": _handle_list,
    "register": _handle_register,
    "evaluate": _handle_evaluate,
    "challenges": _handle_challenges,
    "reopen": _handle_reopen,
}


def _dispatch_reopen_radar(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help", "help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        print(f"Unknown reopen-radar subcommand: {subcmd!r}", file=sys.stderr)
        print(_UNIFIED_HELP, end="")
        return 2
    try:
        return int(handler(forwarded[1:]))
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(str(exc.code), file=sys.stderr)
        return 2
    except (ValueError, KeyError, OSError, json.JSONDecodeError, TypeError) as exc:
        print(f"reopen-radar {subcmd} error: {exc}", file=sys.stderr)
        return 2


def cmd_reopen_radar(args: argparse.Namespace) -> int:
    return _dispatch_reopen_radar(list(getattr(args, "reopen_radar_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_cmd = subparsers.add_parser(
        "reopen-radar",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p_cmd.add_argument("reopen_radar_args", nargs=argparse.REMAINDER)
    p_cmd.set_defaults(func=cmd_reopen_radar)
    return p_cmd


COMMAND_SPEC = CommandSpec(
    name="reopen-radar",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_reopen_radar,
    passthrough=True,
    dispatch=_dispatch_reopen_radar,
    group="intelligence",
)

def __getattr__(name: str) -> Any:
    if name == "ReopenRadarRegistry":
        from fractalpus.reopen_radar import ReopenRadarRegistry

        return ReopenRadarRegistry
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["COMMAND_SPEC", "cmd_reopen_radar", "register_parser"]
