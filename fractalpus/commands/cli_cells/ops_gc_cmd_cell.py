"""Operational bloat TTL garbage collector CLI cell (ops-gc)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.scale_ops.ops_auto_compactor import (
    OpsAutoCompactConfig,
    run_ops_auto_compact,
)
from fractalpus.scale_ops.ops_bloat_gc import SECONDS_PER_DAY

PRIORITY = 100


def _attach_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--ops-dir",
        dest="ops_dir",
        default=None,
        help="Target .ops directory (default: <cwd>/.ops).",
    )
    parser.add_argument(
        "--repo-root",
        dest="repo_root",
        default=None,
        help="Optional repository root for scanning <repo_root>/native/.",
    )
    parser.add_argument(
        "--apply",
        "--no-dry-run",
        dest="apply",
        action="store_true",
        help="Delete expired artifacts instead of previewing.",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="Preview reclaimable artifacts without deleting (default).",
    )
    parser.add_argument(
        "--podcasts-ttl-days",
        dest="podcasts_ttl_days",
        type=float,
        default=7.0,
        help="TTL in days for <ops_dir>/podcasts/ (default: 7).",
    )
    parser.add_argument(
        "--spools-ttl-days",
        dest="spools_ttl_days",
        type=float,
        default=3.0,
        help="TTL in days for <ops_dir>/tool_spools/ (default: 3).",
    )
    parser.add_argument(
        "--stale-ttl-days",
        dest="stale_ttl_days",
        type=float,
        default=1.0,
        help="TTL in days for *.stale.* binaries (default: 1).",
    )
    parser.add_argument(
        "--cache-ttl-days",
        dest="cache_ttl_days",
        type=float,
        default=7.0,
        help="TTL in days for cache / .cache artifacts (default: 7).",
    )
    parser.add_argument(
        "--exorcism-ttl-days",
        dest="exorcism_ttl_days",
        type=float,
        default=7.0,
        help="TTL in days for <ops_dir>/exorcism/*.json reports (default: 7).",
    )
    parser.add_argument(
        "--cursor-ttl-days",
        dest="cursor_ttl_days",
        type=float,
        default=3.0,
        help="TTL in days for dead <ops_dir>/bus_inbox/ cursors (default: 3).",
    )
    parser.add_argument(
        "--wheel-cache-ttl-days",
        dest="wheel_cache_ttl_days",
        type=float,
        default=7.0,
        help="TTL in days for old wheel caches (default: 7).",
    )
    parser.add_argument(
        "--receipt-path",
        dest="receipt_path",
        default=None,
        help="Optional path to write the atomic JSON receipt.",
    )
    parser.add_argument(
        "--json",
        dest="json",
        action="store_true",
        help="Emit structured JSON receipt to stdout.",
    )


def cmd_ops_gc(args: argparse.Namespace) -> int:
    ops_dir = Path(args.ops_dir) if getattr(args, "ops_dir", None) else Path.cwd() / ".ops"
    repo_root = Path(args.repo_root) if getattr(args, "repo_root", None) else None
    apply_changes = bool(getattr(args, "apply", False))

    config = OpsAutoCompactConfig(
        podcasts_ttl_seconds=float(getattr(args, "podcasts_ttl_days", 7.0)) * SECONDS_PER_DAY,
        tool_spools_ttl_seconds=float(getattr(args, "spools_ttl_days", 3.0)) * SECONDS_PER_DAY,
        stale_binaries_ttl_seconds=float(getattr(args, "stale_ttl_days", 1.0)) * SECONDS_PER_DAY,
        cache_ttl_seconds=float(getattr(args, "cache_ttl_days", 7.0)) * SECONDS_PER_DAY,
        exorcism_ttl_seconds=float(getattr(args, "exorcism_ttl_days", 7.0)) * SECONDS_PER_DAY,
        cursor_ttl_seconds=float(getattr(args, "cursor_ttl_days", 3.0)) * SECONDS_PER_DAY,
        wheel_cache_ttl_seconds=float(getattr(args, "wheel_cache_ttl_days", 7.0)) * SECONDS_PER_DAY,
        dry_run=not apply_changes,
        repo_root=repo_root,
    )
    receipt = run_ops_auto_compact(
        ops_dir,
        config=config,
        receipt_path=getattr(args, "receipt_path", None),
    )
    payload = receipt.to_dict()
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        mode = "DRY-RUN" if receipt.dry_run else "APPLY"
        print(
            f"ops-gc [{mode}] scanned={receipt.scanned_count} "
            f"reclaimed={receipt.reclaimed_count} bytes={receipt.bytes_reclaimed} "
            f"skipped={receipt.skipped_count} sha384={receipt.sha384[:12]}"
        )
    return 0 if receipt.ok else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus ops-gc",
        description="Reclaim expired operational bloat artifacts under .ops.",
    )
    _attach_args(parser)
    parser.set_defaults(func=cmd_ops_gc)
    return parser


def register_parser(
    subparsers: Any,
    skip_cmds: set[str] | frozenset[str] | None = None,
) -> set[str]:
    skip = set(skip_cmds or ())
    if "ops-gc" in skip:
        return set()
    p_gc = subparsers.add_parser(
        "ops-gc",
        help="Reclaim expired operational bloat artifacts under .ops.",
    )
    _attach_args(p_gc)
    p_gc.set_defaults(func=cmd_ops_gc)
    return {"ops-gc"}


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    if not raw_argv or raw_argv[0] != "ops-gc":
        return None
    parser = _build_parser()
    try:
        args = parser.parse_args(raw_argv[1:])
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    return cmd_ops_gc(args)


COMMAND_SPEC = CommandSpec(
    name="ops-gc",
    help="Reclaim expired operational bloat artifacts under .ops.",
    register_parser=register_parser,
    handler=cmd_ops_gc,
    passthrough=True,
    dispatch=passthrough_dispatch,
    priority=PRIORITY,
)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "COMMAND_SPEC",
    "cmd_ops_gc",
    "passthrough_dispatch",
    "register_parser",
)
