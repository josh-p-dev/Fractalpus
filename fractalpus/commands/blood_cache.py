"""CLI entry point for incremental native Blood build caching."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import register_command

_HELP = "Run incremental cached builds for native Blood targets"


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser("blood-cache", help=_HELP, description=_HELP)
    parser.add_argument(
        "targets",
        nargs="*",
        default=None,
        help="Optional target names or paths to build (defaults to all targets)",
    )
    parser.add_argument(
        "--workspace-root",
        type=Path,
        default=None,
        help="Repository or native workspace root directory",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Override incremental build cache directory",
    )
    parser.add_argument(
        "--profile",
        choices=("debug", "release"),
        default="debug",
        help="Build profile (default: debug)",
    )
    parser.add_argument(
        "--flag",
        action="append",
        default=[],
        dest="flags",
        help="Extra compiler flag to include in build/cache key (repeatable)",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Inspect cache state without rebuilding targets",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Clear cached entries before evaluating targets",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print machine-readable JSON receipt",
    )
    parser.set_defaults(func=cmd_blood_cache)
    return parser


def _format_summary(payload: dict[str, Any]) -> str:
    status = "ok" if payload.get("ok") else "failed"
    parts = [f"blood-cache {status}"]
    rebuilt = payload.get("targets_rebuilt")
    skipped = payload.get("targets_skipped")
    if isinstance(rebuilt, list):
        parts.append(f"rebuilt={len(rebuilt)}")
    elif isinstance(rebuilt, int):
        parts.append(f"rebuilt={rebuilt}")
    if isinstance(skipped, list):
        parts.append(f"skipped={len(skipped)}")
    elif isinstance(skipped, int):
        parts.append(f"skipped={skipped}")
    cache_hit = payload.get("cache_hit")
    if isinstance(cache_hit, bool):
        parts.append(f"cache_hit={cache_hit}")
    lines = ["  ".join(parts)]
    errors = payload.get("errors")
    if isinstance(errors, list):
        for err in errors:
            lines.append(f"  error: {err}")
    elif payload.get("error"):
        lines.append(f"  error: {payload['error']}")
    return "\n".join(lines)


@register_command(name="blood-cache", help=_HELP, register_parser=register_parser, group="native")
def cmd_blood_cache(args: argparse.Namespace) -> int:
    from fractalpus.blood_build_cache import incremental_build

    receipt = incremental_build(
        workspace_root=args.workspace_root,
        targets=args.targets or None,
        cache_dir=args.cache_dir,
        profile=args.profile,
        flags=tuple(args.flags or ()),
        check_only=args.check_only,
        clean=args.clean,
    )
    payload = receipt.to_dict()
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(_format_summary(payload))
    return 0 if receipt.ok else 1
