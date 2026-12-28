"""Cellular CLI command: ``fractalpus reopen-ideas``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec

_UNIFIED_HELP = """\
usage: fractalpus reopen-ideas <subcommand> [options]

Mine deferred ADRs, TODO(blocked-by:...), and graveyard notes into Reopen Radar.

subcommands:
  scan     Scan repository and idempotently ingest hypotheses into .ops/reopen_radar.jsonl.
  status   Show ingested Reopen Ideas summary from the Reopen Radar store.

Run `fractalpus reopen-ideas <subcommand> --help` for subcommand options.
"""

_COMMAND_HELP = "Mine deferred ADRs, blocked TODOs, and graveyard notes into Reopen Radar."


class _ReopenIdeasParser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # type: ignore[override]
        usage = self.format_usage()
        sys.stderr.write(f"{usage}{self.prog}: error: {message}\n")
        raise SystemExit(2)


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    from fractalpus.reopen_radar.models import DEFAULT_STORE_REL

    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory to scan (default: current directory).",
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


def _handle_scan(argv: list[str]) -> int:
    from fractalpus.pilots.reopen_ideas import scan_and_ingest

    parser = _ReopenIdeasParser(prog="fractalpus reopen-ideas scan")
    _add_common_args(parser)
    parser.add_argument(
        "--no-s2",
        action="store_true",
        help="Disable optional :floor DeepSeek S2 refinement (S0 deterministic only).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and report without writing to the store.",
    )
    args = parser.parse_args(argv)
    report = scan_and_ingest(
        Path(args.repo_root),
        store_path=args.store,
        use_s2=not args.no_s2,
        dry_run=args.dry_run,
    )
    payload = report.to_dict()
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"reopen-ideas scan: mined={report.mined_count} "
            f"ingested={report.ingested_count} "
            f"skipped={report.skipped_existing_count} "
            f"s2_enabled={report.s2_enabled} "
            f"dry_run={report.dry_run}"
        )
        print(f"  store={report.store_path}")
        print(f"  sources={report.source_counts}")
    return 0


def _handle_status(argv: list[str]) -> int:
    from fractalpus.pilots.reopen_ideas import status_summary

    parser = _ReopenIdeasParser(prog="fractalpus reopen-ideas status")
    _add_common_args(parser)
    args = parser.parse_args(argv)
    payload = status_summary(Path(args.repo_root), store_path=args.store)
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"reopen-ideas status: ok={payload.get('ok')} "
            f"total={payload.get('total_count', 0)} "
            f"intake={payload.get('intake_count', 0)} "
            f"dormant={payload.get('dormant_count', 0)} "
            f"reopened={payload.get('reopened_count', 0)}"
        )
        print(f"  store={payload.get('store_path')}")
        print(f"  by_source={payload.get('intake_by_source')}")
    return 0


_SUBCOMMAND_HANDLERS = {
    "scan": _handle_scan,
    "status": _handle_status,
}


def _dispatch_reopen_ideas(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help", "help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        print(f"Unknown reopen-ideas subcommand: {subcmd!r}", file=sys.stderr)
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
        print(f"reopen-ideas {subcmd} error: {exc}", file=sys.stderr)
        return 2


def cmd_reopen_ideas(args: argparse.Namespace) -> int:
    return _dispatch_reopen_ideas(list(getattr(args, "reopen_ideas_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_cmd = subparsers.add_parser(
        "reopen-ideas",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p_cmd.add_argument("reopen_ideas_args", nargs=argparse.REMAINDER)
    p_cmd.set_defaults(func=cmd_reopen_ideas)
    return p_cmd


COMMAND_SPEC = CommandSpec(
    name="reopen-ideas",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_reopen_ideas,
    passthrough=True,
    dispatch=_dispatch_reopen_ideas,
    group="intelligence",
)

__all__ = ["COMMAND_SPEC", "cmd_reopen_ideas", "register_parser"]
