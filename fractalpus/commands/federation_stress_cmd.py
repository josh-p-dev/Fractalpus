"""CLI command cell for `fractalpus federation-stress` (Lane P20-4, Issue #5021)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Support direct execution via `python fractalpus/commands/federation_stress_cmd.py`.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.commands import CommandSpec
from fractalpus.federation_v2.production_tenant_stress import (
    run_production_tenant_stress,
)

_HELP_TEXT = (
    "Run the production multi-tenant federation stress harness and verify "
    "isolation, integrity, and adversarial containment."
)


def _configure_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument(
        "--tenants",
        type=int,
        default=3,
        help="Number of isolated tenants to simulate (default: 3).",
    )
    parser.add_argument(
        "--projects-per-tenant",
        type=int,
        default=2,
        help="Number of projects per tenant (default: 2).",
    )
    parser.add_argument(
        "--items-per-project",
        type=int,
        default=4,
        help="Number of items per project (default: 4).",
    )
    parser.add_argument(
        "--work-dir",
        default=None,
        help="Optional directory for the stress harness workspace.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON stress receipt.",
    )
    return parser


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "federation-stress",
        help=_HELP_TEXT,
    )
    _configure_parser(parser)
    parser.set_defaults(func=cmd_federation_stress)
    return parser


def cmd_federation_stress(args: argparse.Namespace) -> int:
    receipt = run_production_tenant_stress(
        tenants=args.tenants,
        projects_per_tenant=args.projects_per_tenant,
        items_per_project=args.items_per_project,
        work_dir=args.work_dir,
    )
    passed = (
        receipt.ok
        and receipt.integrity_failures == 0
        and receipt.adversarial_leaks == 0
        and receipt.cross_tenant_breaches == 0
    )
    if getattr(args, "json", False):
        print(json.dumps(receipt.to_dict(), indent=2))
    else:
        print(
            f"federation-stress ok={receipt.ok} "
            f"tenants={args.tenants} "
            f"projects_per_tenant={args.projects_per_tenant} "
            f"items_per_project={args.items_per_project} "
            f"integrity_failures={receipt.integrity_failures} "
            f"adversarial_leaks={receipt.adversarial_leaks} "
            f"cross_tenant_breaches={receipt.cross_tenant_breaches}"
        )
    return 0 if passed else 1


COMMAND_SPEC = CommandSpec(
    name="federation-stress",
    help=_HELP_TEXT,
    register_parser=register_parser,
    handler=cmd_federation_stress,
    group="federation",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="federation-stress",
        description=_HELP_TEXT,
    )
    _configure_parser(parser)
    args = parser.parse_args(argv)
    return cmd_federation_stress(args)


if __name__ == "__main__":
    raise SystemExit(main())
