"""Drop-in CLI command cell: ``fractalpus gh-founder-showcase``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.founder_showcase_orchestrator import (
    EXIT_FAILURE,
    EXIT_OK,
    EXIT_PURITY_VIOLATION,
    run_founder_showcase,
    verify_founder_showcase_manifest,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-founder-showcase",
        help="Run or verify the Canon Law 1 Founder Showcase Orchestrator.",
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="Run/orchestrate a Founder showcase plan.",
    )
    parser.add_argument(
        "--verify",
        default=None,
        metavar="PATH",
        help="Verify an existing Founder showcase manifest and its cryptographic PurityReceiptChain + digest (fail-closed).",
    )
    parser.add_argument(
        "--plan",
        default=None,
        metavar="PATH",
        help="Optional JSON plan file describing stages and/or stage_actions.",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        metavar="PATH",
        help="Private output directory (outside git repo) for --run.",
    )
    parser.add_argument(
        "--candidate-bundle",
        default=None,
        metavar="PATH",
        help="Optional candidate capture bundle directory for multimodal A/V delta verification.",
    )
    parser.add_argument(
        "--baseline-bundle",
        default=None,
        metavar="PATH",
        help="Optional baseline capture bundle directory.",
    )
    parser.add_argument(
        "--verification-level",
        choices=("unit_verified", "live_verified"),
        default="unit_verified",
        help="Requested verification level recorded in the manifest.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Enable live mode (still fail-closed on Honesty Ladder).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output to stdout.",
    )
    parser.set_defaults(func=cmd_gh_founder_showcase)
    return parser


def _emit_error(message: str, *, as_json: bool, exit_code: int = EXIT_FAILURE) -> int:
    if as_json:
        print(json.dumps({"verdict": "FAIL", "exit_code": exit_code, "error": message}, indent=2, sort_keys=True))
    else:
        print(f"FAIL exit_code={exit_code} error={message}", file=sys.stderr)
    return exit_code


def _to_payload(result: Any) -> dict[str, Any]:
    if hasattr(result, "to_dict"):
        return result.to_dict()
    if isinstance(result, dict):
        return result
    return {"result": str(result)}


def cmd_gh_founder_showcase(args: argparse.Namespace) -> int:
    as_json = bool(args.json)

    if args.verify is not None:
        passed, exit_code, errors, manifest_payload = verify_founder_showcase_manifest(args.verify)
        exit_code = int(exit_code)
        if as_json:
            payload = {
                "valid": bool(passed),
                "passed": bool(passed),
                "exit_code": exit_code,
                "errors": list(errors),
                "manifest": manifest_payload,
            }
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            verdict = "PASS" if passed and exit_code == EXIT_OK else "FAIL"
            summary = (
                f"{verdict} exit_code={exit_code} "
                f"passed={bool(passed)} "
                f"errors={len(errors)} "
                f"manifest_path={args.verify}"
            )
            stream = sys.stdout if exit_code == EXIT_OK else sys.stderr
            print(summary, file=stream)
        return exit_code if exit_code in (EXIT_OK, EXIT_FAILURE, EXIT_PURITY_VIOLATION) else EXIT_FAILURE

    if not args.output_dir:
        return _emit_error(
            "--output-dir is required when running the Founder Showcase Orchestrator (use --run --output-dir <path> or --verify <manifest>).",
            as_json=as_json,
            exit_code=EXIT_FAILURE,
        )

    stages = None
    stage_actions = None
    if args.plan:
        plan_path = Path(args.plan).expanduser()
        try:
            plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return _emit_error(f"failed to read --plan JSON: {exc}", as_json=as_json, exit_code=EXIT_FAILURE)
        if not isinstance(plan_data, dict):
            return _emit_error("--plan JSON must be an object.", as_json=as_json, exit_code=EXIT_FAILURE)
        stages = plan_data.get("stages")
        stage_actions = plan_data.get("stage_actions")

    try:
        run_kwargs: dict[str, Any] = {
            "output_dir": args.output_dir,
            "stage_actions": stage_actions,
            "candidate_bundle": args.candidate_bundle,
            "baseline_bundle": args.baseline_bundle,
            "live": bool(args.live),
            "requested_verification_level": args.verification_level,
        }
        if stages is not None:
            run_kwargs["stages"] = stages
        manifest, manifest_path = run_founder_showcase(**run_kwargs)
    except PrivatePathViolationError as exc:
        return _emit_error(str(exc), as_json=as_json, exit_code=EXIT_FAILURE)

    payload = _to_payload(manifest)
    payload.setdefault("manifest_path", str(manifest_path))
    exit_code = int(manifest.exit_code)

    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        verdict = payload.get("verdict") or ("PASS" if exit_code == EXIT_OK else "FAIL")
        verification_level = payload.get("verification_level", args.verification_level)
        chain_verified = payload.get("chain_verified", False)
        manifest_path = payload.get("manifest_path", "")
        summary = (
            f"{verdict} exit_code={exit_code} "
            f"verification_level={verification_level} "
            f"chain_verified={chain_verified} "
            f"manifest_path={manifest_path}"
        )
        stream = sys.stdout if exit_code == EXIT_OK else sys.stderr
        print(summary, file=stream)

    return exit_code


COMMAND_SPEC = CommandSpec(
    name="gh-founder-showcase",
    help="Run or verify the Canon Law 1 Founder Showcase Orchestrator.",
    register_parser=register_parser,
    handler=cmd_gh_founder_showcase,
    group="ghost-hands",
)
