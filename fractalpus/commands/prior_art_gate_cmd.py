"""Cellular CLI command: ``fractalpus prior-art-gate``."""

from __future__ import annotations

import argparse
import json

from fractalpus.commands import CommandSpec
from fractalpus.eval.prior_art_gate import verify_prior_art_artifacts


def cmd_prior_art_gate(args: argparse.Namespace) -> int:
    report = verify_prior_art_artifacts(
        list(args.paths),
        repo_root=getattr(args, "repo_root", "."),
        verify_paths=bool(getattr(args, "verify_paths", False)),
        require_citations=bool(getattr(args, "require_citations", False)),
        use_jev=bool(getattr(args, "use_jev", False)),
    )
    if getattr(args, "as_json", False):
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(
            f"prior_art_gate: passed={report.passed} "
            f"total={report.summary.get('total', 0)} "
            f"verified={report.summary.get('verified', 0)} "
            f"not_found={report.summary.get('verified_not_found', 0)} "
            f"shallow_skim={report.summary.get('shallow_skim', 0)} "
            f"violations={len(report.violations)}"
        )
        for v in report.violations:
            print(f"  - {v}")
    return 0 if report.passed else 1


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "prior-art-gate",
        help="Verify research/plan prior-art citations include primary-source receipts.",
    )
    p.add_argument("paths", nargs="+", help="Markdown or PlanContractV1 JSON files to verify.")
    p.add_argument("--repo-root", dest="repo_root", default=".", help="Repository root for --verify-paths.")
    p.add_argument(
        "--verify-paths",
        dest="verify_paths",
        action="store_true",
        help="Verify cited repo-relative file:line receipts exist and are in bounds.",
    )
    p.add_argument(
        "--require-citations",
        dest="require_citations",
        action="store_true",
        help="Fail if zero prior-art citations are found.",
    )
    p.add_argument(
        "--use-jev",
        dest="use_jev",
        action="store_true",
        help="Run optional System-1 Jev depth check.",
    )
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    p.set_defaults(func=cmd_prior_art_gate)
    return p


COMMAND_SPEC = CommandSpec(
    name="prior-art-gate",
    help="Anti-Skim Primary-Source Prior-Art Mechanism Verification Gate.",
    register_parser=register_parser,
    handler=cmd_prior_art_gate,
    group="eval",
)
