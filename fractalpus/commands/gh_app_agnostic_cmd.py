"""Cellular CLI command: ``fractalpus gh-app-agnostic``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.app_agnostic_generalization_crucible import (
    DEFAULT_RECEIPT_PATH,
    DEFAULT_TASK_COUNT,
    AppAgnosticCrucibleConfig,
    audit_source_for_overfitting,
    run_app_agnostic_generalization_crucible,
)


def _build_parser(prog: str = "fractalpus gh-app-agnostic") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Universal App-Agnostic Zero-Overfitting Generalization Crucible & "
            "static anti-overfitting / Canon Law 1 audit gate."
        ),
    )
    parser.add_argument(
        "--tasks",
        type=int,
        default=DEFAULT_TASK_COUNT,
        help=f"Number of randomized unseen GUI tasks to evaluate (default: {DEFAULT_TASK_COUNT}).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=2026,
        help="PRNG seed for unseen GUI layout generation (default: 2026).",
    )
    parser.add_argument(
        "--audit-file",
        default=None,
        help="Run the static anti-overfitting & Canon Law 1 audit gate on a Python file.",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_RECEIPT_PATH),
        help=f"Local output path for JSON telemetry receipt (default: {DEFAULT_RECEIPT_PATH}).",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="Do not write a receipt file to disk.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    if args.audit_file is not None:
        audit_path = Path(args.audit_file)
        if not audit_path.is_file():
            print(f"Error: audit file not found: {audit_path}", file=sys.stderr)
            return 2
        source_code = audit_path.read_text(encoding="utf-8")
        report = audit_source_for_overfitting(source_code, target=str(audit_path))
        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(f"Audit target     : {report.target}")
            print(f"Findings         : {len(report.findings)}")
            for finding in report.findings:
                print(f"  L{finding.line} [{finding.code}] {finding.detail}")
            print(f"Result           : {'PASS' if report.passed else 'FAIL'}")
        return 0 if report.passed else 1

    if int(args.tasks) < 1:
        print(f"Error: --tasks must be >= 1, got {args.tasks}", file=sys.stderr)
        return 2

    cfg = AppAgnosticCrucibleConfig(
        task_count=int(args.tasks),
        seed=int(args.seed),
        output_path=None if args.no_write else args.output,
    )
    receipt = run_app_agnostic_generalization_crucible(cfg)

    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2))
    else:
        print(f"Honesty ladder   : {receipt.honesty_ladder}")
        print(f"Tasks passed     : {receipt.tasks_passed}/{receipt.tasks_evaluated}")
        print(f"Pass rate        : {receipt.generalization_pass_rate:.3f}")
        print(f"Landmark hits    : {receipt.landmark_graph_hits}")
        print(f"Self-corrections : {receipt.self_correction_recoveries}")
        print(f"Canon Law 1      : {'PASS' if receipt.canon_law_1_purity_passed else 'FAIL'}")
        print(f"Anti-overfit     : {'PASS' if receipt.anti_overfitting_gate.passed else 'FAIL'}")
        print(f"Receipt SHA-256  : {receipt.receipt_sha256}")
        print(f"Result           : {'PASS' if receipt.passed else 'FAIL'}")

    return 0 if receipt.passed else 1


def _dispatch_gh_app_agnostic(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_app_agnostic(args: argparse.Namespace) -> int:
    return _dispatch_gh_app_agnostic(list(getattr(args, "gh_app_agnostic_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-app-agnostic",
        add_help=False,
        help="Universal app-agnostic zero-overfitting generalization crucible & audit gate.",
    )
    p.add_argument("gh_app_agnostic_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_app_agnostic)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-app-agnostic",
    help="Universal app-agnostic zero-overfitting generalization crucible & audit gate.",
    register_parser=register_parser,
    handler=cmd_gh_app_agnostic,
    passthrough=True,
    dispatch=_dispatch_gh_app_agnostic,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
