"""Cellular CLI command: ``fractalpus cbom``.

Exposes ``fractalpus cbom scan [--repo-root PATH] [--changed-files ...]
[--emit-cbom PATH] [--json]`` backed by ``fractalpus.security.cbom_scanner``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.security.cbom_scanner import (
    format_blocked_findings,
    has_blocked_findings,
    scan_repository,
    write_cbom_json,
)


def _cmd_scan(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root)
    if not repo_root.exists() or not repo_root.is_dir():
        print(
            f"error: --repo-root does not exist or is not a directory: {repo_root}",
            file=sys.stderr,
        )
        return 2

    report = scan_repository(repo_root, changed_files=args.changed_files)

    if args.emit_cbom is not None:
        write_cbom_json(report, Path(args.emit_cbom))

    blocked = has_blocked_findings(report)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 1 if blocked else 0

    summary = report["summary"]
    if blocked:
        for line in format_blocked_findings(report):
            print(line)
        print(
            f"PQC crypto hygiene FAILED: {summary['deprecated_blocked']} blocked, "
            f"{summary['transitional']} transitional, "
            f"{summary['cnsa2_approved']} CNSA 2.0 approved "
            f"across {summary['files_scanned']} file(s)."
        )
        return 1

    print(
        f"PQC crypto hygiene OK: 0 blocked, "
        f"{summary['transitional']} transitional, "
        f"{summary['cnsa2_approved']} CNSA 2.0 approved "
        f"across {summary['files_scanned']} file(s)."
    )
    return 0


def cmd_cbom(args: argparse.Namespace) -> int:
    handler = getattr(args, "cbom_handler", None)
    if handler is None:
        print(
            "usage: fractalpus cbom scan [--repo-root PATH] [--changed-files ...] [--emit-cbom PATH] [--json]",
            file=sys.stderr,
        )
        return 2
    return int(handler(args))


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "cbom",
        help="Scan repository files for PQC cryptographic hygiene and emit CBOM JSON",
    )
    parser.set_defaults(func=cmd_cbom)
    sub = parser.add_subparsers(dest="cbom_subcommand", metavar="<subcommand>")

    p_scan = sub.add_parser(
        "scan",
        help="Scan repository files for PQC cryptographic hygiene and emit CBOM JSON",
    )
    p_scan.add_argument(
        "--repo-root",
        type=Path,
        default=Path(),
        help="Repository root directory to scan (default: current directory).",
    )
    p_scan.add_argument(
        "--changed-files",
        nargs="*",
        default=None,
        help="Optional list of changed file paths (absolute or relative to --repo-root).",
    )
    p_scan.add_argument(
        "--emit-cbom",
        type=Path,
        default=None,
        help="Optional path to write deterministic sorted CBOM JSON.",
    )
    p_scan.add_argument(
        "--json",
        action="store_true",
        help="Emit the full JSON report to stdout.",
    )
    p_scan.set_defaults(cbom_handler=_cmd_scan)

    return parser


COMMAND_SPEC = CommandSpec(
    name="cbom",
    help="Scan repository files for PQC cryptographic hygiene and emit CBOM JSON",
    register_parser=register_parser,
    handler=cmd_cbom,
    group="security",
)
