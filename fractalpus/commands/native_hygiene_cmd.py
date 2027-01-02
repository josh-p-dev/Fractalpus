"""CLI entry point for SHA-256-verified native Bucket-A public-hygiene scanning."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import register_command

_HELP = "Run Bucket-A public-hygiene scan via SHA-256-verified native binary with Python fallback"


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser("native-hygiene", help=_HELP, description=_HELP)
    parser.add_argument(
        "--path",
        type=Path,
        default=Path.cwd(),
        help="File or directory to scan for Bucket-A hygiene issues",
    )
    parser.add_argument(
        "--expected-sha256",
        type=str,
        default=None,
        help="Optional expected SHA-256 hex digest for fractalpus-native",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Optional path to native release manifest JSON for SHA-256 verification",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON output",
    )
    parser.set_defaults(func=cmd_native_hygiene)
    return parser


@register_command(
    name="native-hygiene",
    help=_HELP,
    register_parser=register_parser,
    group="native",
)
def cmd_native_hygiene(args: argparse.Namespace) -> int:
    from fractalpus.native_cutover.hygiene_native_bridge import run_native_hygiene_scan

    report = run_native_hygiene_scan(
        args.path,
        expected_sha256=args.expected_sha256,
        manifest_path=args.manifest,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        engine = "native" if report["used_native"] else "python"
        status = "CLEAN" if report["ok"] else "FINDINGS"
        reason = (
            f" fallback={report['fallback_reason']}"
            if report["fallback_reason"]
            else ""
        )
        print(
            f"{status}  engine={engine}  scanned={report['scanned_count']}"
            f"  findings={len(report['findings'])}  {report['latency_ms']:.2f} ms{reason}"
        )
        for finding in report["findings"]:
            print(
                f"  {finding.get('file', '?')}:{finding.get('line', '?')}"
                f"  [{finding.get('rule', 'hygiene')}]  {finding.get('preview', '')}"
            )
    return 0 if report["ok"] else 1
