"""Cellular CLI command: ``fractalpus frontier-reopen-wisdom``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec

_UNIFIED_HELP = """\
usage: fractalpus frontier-reopen-wisdom <subcommand> [options]

Fast .worktrees-immune reopen scanning, telemetry predicate grounding & graveyard wisdom sync.

subcommands:
  scan-fast     Run fast reopen-ideas scan with .worktrees & build-cache pruning.
  ground-check  Validate metric keys or store hypotheses against grounded telemetry registry.
  wisdom-sync   Sync graveyard/ADR/TODO wisdom with fail-closed predicate binding & signed unlocks.
  verify        Verify all Reopen Wisdom invariants fail-closed.
  status        Show Reopen Radar, telemetry registry, and wisdom receipt status.

Run `fractalpus frontier-reopen-wisdom <subcommand> --help` for subcommand options.
"""

_COMMAND_HELP = (
    "Fast .worktrees-immune reopen scanning, telemetry grounding & graveyard wisdom sync."
)


class _FrontierReopenWisdomParser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # type: ignore[override]
        usage = self.format_usage()
        sys.stderr.write(f"{usage}{self.prog}: error: {message}\n")
        raise SystemExit(2)


def _safe_is_file(raw: str | Path | None) -> bool:
    """Guard Path.is_file() against inline JSON strings & Linux ENAMETOOLONG (Errno 36)."""
    if raw is None:
        return False
    text = str(raw).strip()
    if not text or text.lstrip().startswith(("{", "[")):
        return False
    try:
        return Path(text).is_file()
    except OSError:
        return False


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    from fractalpus.reopen_radar.models import DEFAULT_STORE_REL

    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory (default: current directory).",
    )
    parser.add_argument(
        "--store",
        default=DEFAULT_STORE_REL,
        help=f"Path to Reopen Radar JSONL store (default: {DEFAULT_STORE_REL}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )


def _handle_scan_fast(argv: list[str]) -> int:
    from fractalpus.commands.reopen_ideas_cmd import scan_reopen_ideas_fast

    parser = _FrontierReopenWisdomParser(prog="fractalpus frontier-reopen-wisdom scan-fast")
    _add_common_args(parser)
    parser.add_argument(
        "--no-s2",
        action="store_true",
        help="Disable optional S2 refinement (S0 deterministic only).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and report without writing to the store.",
    )
    args = parser.parse_args(argv)
    payload = scan_reopen_ideas_fast(
        Path(args.repo_root),
        store_path=args.store,
        use_s2=not args.no_s2,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"frontier-reopen-wisdom scan-fast: scanned={payload.get('scanned_files', 0)} "
            f"mined={payload.get('mined_count', 0)} "
            f"elapsed_ms={payload.get('elapsed_ms', 0.0)} "
            f"worktrees_pruned={payload.get('worktrees_pruned', False)}"
        )
    return 0


def _handle_ground_check(argv: list[str]) -> int:
    from fractalpus.reopen_radar.registry import ReopenRadarRegistry
    from fractalpus.reopen_radar.telemetry import (
        DEFAULT_TELEMETRY_REGISTRY,
        validate_predicate_grounding,
    )

    parser = _FrontierReopenWisdomParser(prog="fractalpus frontier-reopen-wisdom ground-check")
    _add_common_args(parser)
    parser.add_argument(
        "--metric-key",
        action="append",
        default=[],
        help="Metric key to validate (repeatable). If omitted, audits all hypotheses in --store.",
    )
    parser.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if any ungrounded metric key is detected.",
    )
    args = parser.parse_args(argv)
    root = Path(args.repo_root).resolve()

    if args.metric_key:
        report = validate_predicate_grounding(
            args.metric_key,
            registry=DEFAULT_TELEMETRY_REGISTRY,
        )
        payload: dict[str, Any] = {
            "ok": report["grounded"],
            "mode": "metric_keys",
            "repo_root": str(root),
            **report,
        }
    else:
        reg = ReopenRadarRegistry(store_path=args.store, repo_root=root)
        hyps = reg.list_all()
        ungrounded_hypotheses: list[dict[str, Any]] = []
        total_conditions = 0
        ungrounded_count = 0
        for hyp in hyps:
            if not hyp.conditions:
                continue
            audit = validate_predicate_grounding(
                hyp.conditions,
                registry=DEFAULT_TELEMETRY_REGISTRY,
            )
            total_conditions += audit["total_conditions"]
            if not audit["grounded"]:
                ungrounded_count += audit["ungrounded_count"]
                ungrounded_hypotheses.append(
                    {
                        "hypothesis_id": hyp.hypothesis_id,
                        "ungrounded": audit["ungrounded"],
                    }
                )
        payload = {
            "ok": ungrounded_count == 0,
            "mode": "store",
            "repo_root": str(root),
            "store_path": str(reg.store_path),
            "hypotheses_checked": len(hyps),
            "total_conditions": total_conditions,
            "ungrounded_count": ungrounded_count,
            "ungrounded_hypotheses": ungrounded_hypotheses,
        }

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"frontier-reopen-wisdom ground-check: ok={payload['ok']} "
            f"mode={payload['mode']} ungrounded={payload.get('ungrounded_count', 0)}"
        )
    if args.fail_on_violation and not payload["ok"]:
        return 1
    return 0


def _handle_wisdom_sync(argv: list[str]) -> int:
    from fractalpus.reopen_radar.graveyard_wisdom_pipeline import (
        DEFAULT_GRAVEYARD_REL,
        sync_graveyard_wisdom,
    )
    from fractalpus.reopen_radar.telemetry import UngroundedPredicateError

    parser = _FrontierReopenWisdomParser(prog="fractalpus frontier-reopen-wisdom wisdom-sync")
    _add_common_args(parser)
    parser.add_argument(
        "--graveyard",
        default=DEFAULT_GRAVEYARD_REL,
        help=f"Path to graveyard JSONL (default: {DEFAULT_GRAVEYARD_REL}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate without persisting store or receipt mutations.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail closed with non-zero exit code on any ungrounded predicate.",
    )
    args = parser.parse_args(argv)
    root = Path(args.repo_root).resolve()
    graveyard_arg = args.graveyard
    if _safe_is_file(graveyard_arg):
        graveyard_path: Path | None = Path(graveyard_arg).resolve()
    else:
        graveyard_path = root / graveyard_arg

    try:
        report = sync_graveyard_wisdom(
            root,
            store_path=args.store,
            graveyard_path=graveyard_path,
            dry_run=args.dry_run,
            strict=args.strict,
        )
    except UngroundedPredicateError as exc:
        err_payload = {"ok": False, **exc.to_dict()}
        if args.json:
            print(json.dumps(err_payload, indent=2, ensure_ascii=False))
        else:
            print(f"frontier-reopen-wisdom wisdom-sync rejected: {exc}", file=sys.stderr)
        return 1

    payload = {"ok": True, **report.to_dict()}
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"frontier-reopen-wisdom wisdom-sync: ingested={report.ingested_count} "
            f"unlocked={report.unlocked_count} rejected={report.rejected_ungrounded_count} "
            f"elapsed_ms={report.elapsed_ms}"
        )
    return 0


def _handle_verify(argv: list[str]) -> int:
    from fractalpus.reopen_radar.graveyard_wisdom_pipeline import (
        verify_reopen_wisdom_invariants,
    )

    parser = _FrontierReopenWisdomParser(prog="fractalpus frontier-reopen-wisdom verify")
    _add_common_args(parser)
    parser.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if any invariant fails.",
    )
    args = parser.parse_args(argv)
    payload = verify_reopen_wisdom_invariants(
        Path(args.repo_root),
        store_path=args.store,
    )
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"frontier-reopen-wisdom verify: ok={payload['ok']} "
            f"violations={len(payload.get('violations', []))}"
        )
    if args.fail_on_violation and not payload["ok"]:
        return 1
    return 0


def _handle_status(argv: list[str]) -> int:
    from fractalpus.reopen_radar.graveyard_wisdom_pipeline import (
        DEFAULT_GRAVEYARD_REL,
        DEFAULT_WISDOM_RECEIPTS_REL,
    )
    from fractalpus.reopen_radar.registry import ReopenRadarRegistry
    from fractalpus.reopen_radar.telemetry import (
        DEFAULT_TELEMETRY_REGISTRY,
        collect_telemetry_snapshot,
    )

    parser = _FrontierReopenWisdomParser(prog="fractalpus frontier-reopen-wisdom status")
    _add_common_args(parser)
    args = parser.parse_args(argv)
    root = Path(args.repo_root).resolve()
    reg = ReopenRadarRegistry(store_path=args.store, repo_root=root)
    summary = reg.status_summary()
    snapshot, sources = collect_telemetry_snapshot(root)
    receipts_file = root / DEFAULT_WISDOM_RECEIPTS_REL
    graveyard_file = root / DEFAULT_GRAVEYARD_REL
    payload = {
        "ok": True,
        "repo_root": str(root),
        "reopen_radar": summary,
        "telemetry_registry": {
            "registered_keys_count": len(DEFAULT_TELEMETRY_REGISTRY.canonical_keys()),
            "canonical_keys": list(DEFAULT_TELEMETRY_REGISTRY.canonical_keys()),
        },
        "live_telemetry_keys_count": len(snapshot),
        "live_telemetry_sources": list(sources),
        "graveyard_present": graveyard_file.is_file(),
        "wisdom_receipts_present": receipts_file.is_file(),
        "wisdom_receipts_path": str(receipts_file),
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"frontier-reopen-wisdom status: ok=True "
            f"dormant={summary.get('dormant_count', 0)} "
            f"reopened={summary.get('reopened_count', 0)} "
            f"registered_keys={len(DEFAULT_TELEMETRY_REGISTRY.canonical_keys())}"
        )
    return 0


_SUBCOMMAND_HANDLERS = {
    "scan-fast": _handle_scan_fast,
    "ground-check": _handle_ground_check,
    "wisdom-sync": _handle_wisdom_sync,
    "verify": _handle_verify,
    "status": _handle_status,
}


def _dispatch_frontier_reopen_wisdom(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help", "help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        print(f"Unknown frontier-reopen-wisdom subcommand: {subcmd!r}", file=sys.stderr)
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
        print(f"frontier-reopen-wisdom {subcmd} error: {exc}", file=sys.stderr)
        return 2


def cmd_frontier_reopen_wisdom(args: argparse.Namespace) -> int:
    return _dispatch_frontier_reopen_wisdom(
        list(getattr(args, "frontier_reopen_wisdom_args", []) or [])
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_cmd = subparsers.add_parser(
        "frontier-reopen-wisdom",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p_cmd.add_argument("frontier_reopen_wisdom_args", nargs=argparse.REMAINDER)
    p_cmd.set_defaults(func=cmd_frontier_reopen_wisdom)
    return p_cmd


COMMAND_SPEC = CommandSpec(
    name="frontier-reopen-wisdom",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_frontier_reopen_wisdom,
    passthrough=True,
    dispatch=_dispatch_frontier_reopen_wisdom,
    group="intelligence",
)

__all__ = ["COMMAND_SPEC", "cmd_frontier_reopen_wisdom", "register_parser"]
