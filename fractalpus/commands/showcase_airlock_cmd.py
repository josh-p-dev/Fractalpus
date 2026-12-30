"""Drop-in CLI command cell for ``fractalpus showcase-airlock``."""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.quality.showcase_airlock_gate import (
    audit_paths,
    format_report_text,
)


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "showcase-airlock",
        help="Fail-closed public/private airlock audit gate for showcase and release bundles",
    )
    parser.add_argument(
        "targets",
        nargs="+",
        help="Files or directories to audit",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit structured JSON audit output",
    )
    parser.add_argument(
        "--hmac-key-env",
        default=None,
        help="Optional environment variable name holding the HMAC key for receipt verification",
    )
    parser.add_argument(
        "--allow-asset-manifest",
        default=None,
        help="Optional path to JSON asset allowlist mapping relative paths to expected sha256",
    )
    parser.set_defaults(func=cmd_showcase_airlock)
    return parser


def cmd_showcase_airlock(args: argparse.Namespace) -> int:
    hmac_key: bytes | None = None
    if args.hmac_key_env:
        raw_key = os.environ.get(args.hmac_key_env)
        if not raw_key:
            msg = f"HMAC key environment variable {args.hmac_key_env!r} is missing or empty"
            if args.as_json:
                print(json.dumps({"passed": False, "error": msg}, indent=2, sort_keys=True))
            else:
                print(f"ERROR: {msg}")
            return 1
        hmac_key = raw_key.encode("utf-8")

    report = audit_paths(
        args.targets,
        hmac_key=hmac_key,
        allow_asset_manifest=args.allow_asset_manifest,
    )
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(format_report_text(report))

    return 0 if report.passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="showcase-airlock")
    subparsers = parser.add_subparsers(dest="_cmd")
    cmd_parser = register_parser(subparsers)
    args = cmd_parser.parse_args(argv)
    return cmd_showcase_airlock(args)


COMMAND_SPEC = CommandSpec(
    name="showcase-airlock",
    help="Fail-closed public/private airlock audit gate for showcase and release bundles",
    register_parser=register_parser,
    handler=cmd_showcase_airlock,
    group="quality",
)


if __name__ == "__main__":
    raise SystemExit(main())
