#!/usr/bin/env python3
"""CLI gate for PQC cryptographic hygiene and CBOM emission."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path = [str(_REPO_ROOT), *sys.path]

from fractalpus.security.cbom_scanner import (
    format_blocked_findings,
    has_blocked_findings,
    scan_repository,
    write_cbom_json,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Scan repository files for PQC cryptographic hygiene and emit CBOM JSON."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=_REPO_ROOT,
        help="Repository root directory to scan (default: repo root).",
    )
    parser.add_argument(
        "--changed-files",
        nargs="*",
        default=None,
        help="Optional list of changed file paths (absolute or relative to --repo-root).",
    )
    parser.add_argument(
        "--emit-cbom",
        type=Path,
        default=None,
        help="Optional path to write deterministic sorted CBOM JSON.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the full JSON report to stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root)
    if not repo_root.exists() or not repo_root.is_dir():
        print(
            f"error: --repo-root does not exist or is not a directory: {repo_root}",
            file=sys.stderr,
        )
        return 2

    report = scan_repository(repo_root, changed_files=args.changed_files)

    if args.emit_cbom is not None:
        write_cbom_json(report, args.emit_cbom)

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


if __name__ == "__main__":
    raise SystemExit(main())
