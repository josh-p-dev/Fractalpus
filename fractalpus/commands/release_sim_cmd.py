"""CLI command cell for `fractalpus release-sim` (Lane P8-4, Issue #4898)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Support direct execution via `python fractalpus/commands/release_sim_cmd.py`.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.commands import CommandSpec
from fractalpus.release_train.autonomous_release_sim import (
    run_autonomous_release_sim,
)


def _configure_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON simulation result.",
    )
    parser.add_argument(
        "--inject-canary-failure",
        action="store_true",
        help="Inject a canary failure to prove transactional rollback.",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="Optional directory for the hermetic simulation workspace.",
    )
    parser.add_argument(
        "--from-version",
        default="7.24.0",
        help="Starting semver version (default: 7.24.0).",
    )
    parser.add_argument(
        "--to-version",
        default="7.25.0",
        help="Target semver version (default: 7.25.0).",
    )
    return parser


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "release-sim",
        help="Run the hermetic autonomous micro-release & downstream auto-upgrade simulator.",
    )
    _configure_parser(parser)
    parser.set_defaults(func=cmd_release_sim)
    return parser


def cmd_release_sim(args: argparse.Namespace) -> int:
    result = run_autonomous_release_sim(
        from_version=args.from_version,
        to_version=args.to_version,
        workspace=args.workspace,
        inject_canary_failure=bool(args.inject_canary_failure),
    )
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        print(
            f"release-sim status={result['status']} "
            f"from={result['from_version']} to={result['to_version']} "
            f"tag={result['tag']} rolled_back={result['rolled_back']}"
        )
        if result.get("error"):
            print(f"error: {result['error']}")
    return 0 if result["ok"] else 1


COMMAND_SPEC = CommandSpec(
    name="release-sim",
    help="Run the hermetic autonomous micro-release & downstream auto-upgrade simulator.",
    register_parser=register_parser,
    handler=cmd_release_sim,
    group="release",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="release-sim",
        description="Run the hermetic autonomous micro-release & downstream auto-upgrade simulator.",
    )
    _configure_parser(parser)
    args = parser.parse_args(argv)
    return cmd_release_sim(args)


if __name__ == "__main__":
    raise SystemExit(main())
