"""Cross-repo organizational learning uplift auditor CLI cell (org-learning)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.memory.org_learning_auditor import (
    DEFAULT_ZOMBIE_MIN_INVOCATIONS,
    audit_org_learning,
)

PRIORITY = 100


def _attach_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo",
        dest="repo",
        default=None,
        help="Primary repository root to audit (default: current working directory).",
    )
    parser.add_argument(
        "--downstream",
        "--downstream-repo",
        dest="downstream_repos",
        action="append",
        default=[],
        help="Downstream repository root to include (repeatable).",
    )
    parser.add_argument(
        "--zombie-min-invocations",
        dest="zombie_min_invocations",
        type=int,
        default=DEFAULT_ZOMBIE_MIN_INVOCATIONS,
        help=(
            "Minimum invocations with zero effective outcomes to flag a zombie role "
            f"(default: {DEFAULT_ZOMBIE_MIN_INVOCATIONS})."
        ),
    )
    parser.add_argument(
        "--receipt-path",
        dest="receipt_path",
        default=None,
        help="Optional path to write the atomic JSON receipt.",
    )
    parser.add_argument(
        "--no-write-receipt",
        dest="no_write_receipt",
        action="store_true",
        default=False,
        help="Do not persist the JSON receipt to disk.",
    )
    parser.add_argument(
        "--fail-on-zombies",
        dest="fail_on_zombies",
        action="store_true",
        default=False,
        help="Exit with code 1 when any zombie role is detected.",
    )
    parser.add_argument(
        "--json",
        dest="json",
        action="store_true",
        default=False,
        help="Emit structured JSON receipt to stdout.",
    )


def _format_summary(receipt: dict[str, Any]) -> str:
    repos_scanned = receipt.get("repos_scanned", [])
    positive_roles = receipt.get("positive_uplift_roles", [])
    zombie_roles = receipt.get("zombie_roles", [])
    receipt_path = str(receipt.get("receipt_path") or "")

    lines = [
        (
            f"org-learning repos_scanned={len(repos_scanned)} "
            f"total_roles={receipt.get('total_roles', 0)} "
            f"total_invoked={receipt.get('total_invoked', 0)} "
            f"total_effective={receipt.get('total_effective', 0)}"
        ),
        f"positive_uplift_roles={','.join(positive_roles) if positive_roles else 'none'}",
        f"zombie_roles={','.join(zombie_roles) if zombie_roles else 'none'}",
    ]
    if receipt_path:
        lines.append(f"receipt_path={receipt_path}")
    return "\n".join(lines)


def cmd_org_learning(args: argparse.Namespace) -> int:
    primary_repo = Path(args.repo) if getattr(args, "repo", None) else Path.cwd()
    downstream_repos = list(getattr(args, "downstream_repos", None) or [])
    zombie_min_invocations = int(
        getattr(args, "zombie_min_invocations", DEFAULT_ZOMBIE_MIN_INVOCATIONS)
    )
    receipt_path = getattr(args, "receipt_path", None)
    write_receipt = not bool(getattr(args, "no_write_receipt", False))
    fail_on_zombies = bool(getattr(args, "fail_on_zombies", False))

    receipt = audit_org_learning(
        primary_repo,
        downstream_repos,
        zombie_min_invocations=zombie_min_invocations,
        receipt_path=receipt_path,
        write_receipt=write_receipt,
    )
    if getattr(args, "json", False):
        print(json.dumps(receipt, indent=2, sort_keys=True))
    else:
        print(_format_summary(receipt))

    if fail_on_zombies and receipt.get("zombie_roles"):
        return 1
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus org-learning",
        description="Audit cross-repo role outcome uplift and detect zombie roles.",
    )
    _attach_args(parser)
    parser.set_defaults(func=cmd_org_learning)
    return parser


def register_parser(
    subparsers: Any,
    skip_cmds: set[str] | frozenset[str] | None = None,
) -> set[str]:
    skip = set(skip_cmds or ())
    if "org-learning" in skip:
        return set()
    p_org = subparsers.add_parser(
        "org-learning",
        help="Audit cross-repo role outcome uplift and detect zombie roles.",
    )
    _attach_args(p_org)
    p_org.set_defaults(func=cmd_org_learning)
    return {"org-learning"}


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    if not raw_argv or raw_argv[0] != "org-learning":
        return None
    parser = _build_parser()
    try:
        args = parser.parse_args(raw_argv[1:])
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    return cmd_org_learning(args)


COMMAND_SPEC = CommandSpec(
    name="org-learning",
    help="Audit cross-repo role outcome uplift and detect zombie roles.",
    register_parser=register_parser,
    handler=cmd_org_learning,
    passthrough=True,
    dispatch=passthrough_dispatch,
    priority=PRIORITY,
)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "COMMAND_SPEC",
    "cmd_org_learning",
    "passthrough_dispatch",
    "register_parser",
)
