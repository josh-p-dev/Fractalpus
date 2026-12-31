"""Cellular CLI command: ``fractalpus end-user-proof``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from fractalpus.commands import CommandSpec

DEFAULT_OUTPUT_DIR = Path(".ops") / "receipts" / "end_user_proof"


def _build_parser(prog: str = "fractalpus end-user-proof") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="End-user acceptance proof pack runner and signed report verifier.",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=(
            "Directory to write JSON and Markdown acceptance reports "
            f"(default: {DEFAULT_OUTPUT_DIR})."
        ),
    )
    parser.add_argument(
        "--wheel-path",
        default=None,
        help="Optional path to a built Fractalpus wheel to validate.",
    )
    parser.add_argument(
        "--verify-report",
        default=None,
        metavar="JSON_PATH",
        help="Verify an existing signed JSON acceptance report and exit 0 if valid else 1.",
    )
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="Run lightweight environment probe without full sterile repo setup.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    if args.verify_report:
        from fractalpus.release_train.end_user_proof_pack import (
            verify_end_user_proof_report,
        )

        ok, reason = verify_end_user_proof_report(args.verify_report)
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": bool(ok),
                        "reason": reason,
                        "report_path": args.verify_report,
                    },
                    indent=2,
                    default=str,
                )
            )
        else:
            status = "VALID" if ok else "INVALID"
            print(f"Report verification : {status}")
            print(f"Report path         : {args.verify_report}")
            print(f"Reason              : {reason}")
        return 0 if ok else 1

    from fractalpus.release_train.end_user_proof_pack import (
        run_end_user_proof_pack,
        verify_end_user_proof_report,
    )

    report = run_end_user_proof_pack(
        output_dir=args.output_dir,
        wheel_path=args.wheel_path,
        probe_only=bool(args.probe_only),
    )
    payload = report.to_dict()
    sig_ok, sig_reason = verify_end_user_proof_report(payload)
    overall_passed = bool(getattr(report, "overall_passed", False))
    passed = overall_passed and bool(sig_ok)

    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        checks = payload.get("checks") or []
        leakage = payload.get("leakage_findings") or []
        print(f"Mode                : {payload.get('mode')}")
        print(f"Overall passed      : {overall_passed}")
        print(f"Checks              : {len(checks)}")
        print(f"Leakage findings    : {len(leakage)}")
        print(f"Signature SHA-256   : {payload.get('signature_sha256')}")
        print(f"Signature verified  : {sig_ok} ({sig_reason})")
        if payload.get("json_report_path"):
            print(f"JSON report         : {payload.get('json_report_path')}")
        if payload.get("markdown_report_path"):
            print(f"Markdown report     : {payload.get('markdown_report_path')}")
        print(f"Result              : {'PASS' if passed else 'FAIL'}")

    return 0 if passed else 1


def _dispatch_end_user_proof(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_end_user_proof(args: argparse.Namespace) -> int:
    return _dispatch_end_user_proof(
        list(getattr(args, "end_user_proof_args", []) or [])
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "end-user-proof",
        add_help=False,
        help="End-user acceptance proof pack runner and signed report verifier.",
    )
    p.add_argument("end_user_proof_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_end_user_proof)
    return p


COMMAND_SPEC = CommandSpec(
    name="end-user-proof",
    help="End-user acceptance proof pack runner and signed report verifier.",
    register_parser=register_parser,
    handler=cmd_end_user_proof,
    passthrough=True,
    dispatch=_dispatch_end_user_proof,
    group="release",
)


if __name__ == "__main__":
    raise SystemExit(main())
