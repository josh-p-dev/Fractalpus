"""Cellular CLI command: ``fractalpus pre-pr-antibodies`` ($0 pre-PR antibody gate)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.review_antibodies import (
    mine_hold_receipts,
    run_pre_pr_antibodies,
)
from fractalpus.rsi.ci_bounce_preflight import run_ci_bounce_preflight


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return

    ok = bool(payload.get("ok", True))
    mode = payload.get("mode", "check")
    if mode == "mine":
        rule_count = len(payload.get("rules", []))
        print(f"Compiled {rule_count} antibody rule(s) (cost_usd={payload.get('cost_usd', 0.0)}).")
        return

    findings = payload.get("findings", [])
    status = "PASS" if ok else "FAIL"
    print(
        f"pre-pr-antibodies: {status} "
        f"({len(findings)} finding(s), cost_usd={payload.get('cost_usd', 0.0)})"
    )
    for finding in findings:
        rule_id = finding.get("rule_id", "unknown")
        path = finding.get("path", "")
        message = finding.get("message", "")
        print(f"  - [{rule_id}] {path}: {message}")


def cmd_pre_pr_antibodies(args: argparse.Namespace) -> int:
    repo_root = Path(getattr(args, "repo_root", ".")).resolve()
    as_json = bool(getattr(args, "json", False))
    do_mine = bool(getattr(args, "mine", False))
    do_check = bool(getattr(args, "check", False))
    do_ci_bounce = bool(getattr(args, "ci_bounce", False))
    base_ref = getattr(args, "base", None)

    if do_ci_bounce:
        result = run_ci_bounce_preflight(repo_root, base_ref=base_ref)
        payload = result.to_dict()
        payload["mode"] = "ci-bounce"
        _emit(payload, as_json=as_json)
        return 0 if result.ok else 1

    if do_mine and not do_check:
        mined = mine_hold_receipts(repo_root)
        payload = dict(mined)
        payload.setdefault("ok", True)
        payload.setdefault("mode", "mine")
        _emit(payload, as_json=as_json)
        return 0

    if do_mine and do_check:
        mined = mine_hold_receipts(repo_root)
        result = run_pre_pr_antibodies(repo_root, base_ref=base_ref)
        payload = result.to_dict()
        payload["mode"] = "mine+check"
        payload["mined"] = mined
        _emit(payload, as_json=as_json)
        return 0 if result.ok else 1

    result = run_pre_pr_antibodies(repo_root, base_ref=base_ref)
    payload = result.to_dict()
    payload["mode"] = "check"
    _emit(payload, as_json=as_json)
    return 0 if result.ok else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "pre-pr-antibodies",
        help="Mine peer-review HOLD receipts and run the $0 pre-PR antibody gate.",
    )
    parser.add_argument(
        "--mine",
        action="store_true",
        help="Mine HOLD receipts and compile .ops/review_antibodies.json.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run the $0 pre-PR antibody gate (default action if neither flag is set).",
    )
    parser.add_argument(
        "--ci-bounce",
        action="store_true",
        help="Run fast data-driven pre-push CI bounce preflight guards.",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Git base ref for diff discovery.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root path.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit deterministic JSON output.",
    )
    parser.set_defaults(func=cmd_pre_pr_antibodies)
    return parser


COMMAND_SPEC = CommandSpec(
    name="pre-pr-antibodies",
    help="Mine peer-review HOLD receipts and run the $0 pre-PR antibody gate.",
    register_parser=register_parser,
    handler=cmd_pre_pr_antibodies,
    group="gates",
)
