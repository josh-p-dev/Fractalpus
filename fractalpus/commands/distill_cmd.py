"""Cellular CLI command: ``fractalpus distill``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from fractalpus.commands import CommandSpec
from fractalpus.distiller.shift_distiller import (
    DEFAULT_MAX_BYTES,
    distill_shift_context,
)


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "distill",
        help="Distill active sub-trees, git state, PRs, and invariants into a <=4KB lossless shift handoff",
    )
    parser.add_argument("--repo", default=None, help="Repository path (defaults to CWD)")
    parser.add_argument(
        "--registry",
        default=None,
        help="Path to active sub-tree registry JSON or shift-card directory",
    )
    parser.add_argument(
        "--prs-json",
        default=None,
        help="Path to live PRs JSON snapshot",
    )
    parser.add_argument(
        "--fetch-live-prs",
        action="store_true",
        help="Optionally query `gh pr list` with a strict short timeout when --prs-json is omitted",
    )
    parser.add_argument(
        "--invariants-file",
        default=None,
        help="Path to invariants/blockers JSON or Markdown file",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help=f"Target UTF-8 byte budget for SHIFT_HANDOFF.md (default: {DEFAULT_MAX_BYTES})",
    )
    parser.add_argument(
        "--out-md",
        default=None,
        help="Output path for SHIFT_HANDOFF.md",
    )
    parser.add_argument(
        "--out-json",
        default=None,
        help="Output path for SHIFT_HANDOFF.json",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON result to stdout",
    )
    parser.set_defaults(func=cmd_distill)
    return parser


def cmd_distill(args: argparse.Namespace) -> int:
    try:
        result = distill_shift_context(
            repo_dir=Path(args.repo).expanduser().resolve() if args.repo else None,
            registry_path=args.registry,
            prs_json_path=args.prs_json,
            fetch_live_prs=bool(getattr(args, "fetch_live_prs", False)),
            invariants_file=args.invariants_file,
            max_bytes=int(args.max_bytes),
            out_md=args.out_md,
            out_json=args.out_json,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(result.markdown, end="")
    return 0 if result.lossless_check.passed else 1


COMMAND_SPEC = CommandSpec(
    name="distill",
    help="Distill active context into a <=4KB lossless shift handoff (<500ms)",
    register_parser=register_parser,
    handler=cmd_distill,
    group="ops",
)
