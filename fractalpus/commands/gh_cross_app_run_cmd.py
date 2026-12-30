"""Drop-in CLI command cell: ``fractalpus gh-cross-app-run``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
)
from fractalpus.ghost_hands.live_cross_app_runner import (
    load_workflow_from_json,
    plan_cross_app_seats,
    run_cross_app_workflow,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

DEFAULT_CAPTURES_DIR = Path(".ops") / "captures"
SEAT_PROFILE_CHOICES = ("browser", "blender", "audio_daw", "mixed")


def _to_payload(obj: Any) -> Any:
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if isinstance(obj, dict):
        return obj
    return {"result": str(obj)}


def _emit_error(message: str, *, exit_code: int, as_json: bool) -> int:
    if as_json:
        print(
            json.dumps(
                {"ok": False, "exit_code": exit_code, "error": message},
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(f"FAIL (exit {exit_code}): {message}", file=sys.stderr)
    return exit_code


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-cross-app-run",
        help="Run or dry-run a live cross-app Ghost Hands workflow with Canon Law 1 input purity checks.",
    )
    parser.add_argument(
        "--workflow",
        required=True,
        help="Path to cross-app workflow JSON file.",
    )
    parser.add_argument(
        "--dry-run",
        "--plan-only",
        dest="plan_only",
        action="store_true",
        help="Compute headroom seat plan and Canon Law 1 validation without executing steps.",
    )
    parser.add_argument(
        "--captures-dir",
        default=str(DEFAULT_CAPTURES_DIR),
        help=f"Directory for writing receipt JSONL bundle (default: {DEFAULT_CAPTURES_DIR}).",
    )
    parser.add_argument(
        "--seat-profile",
        default="mixed",
        choices=SEAT_PROFILE_CHOICES,
        help="Seat resource profile for headroom planning (default: mixed).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.set_defaults(func=cmd_gh_cross_app_run)
    return parser


def cmd_gh_cross_app_run(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    try:
        workflow = load_workflow_from_json(Path(args.workflow).expanduser())
        if args.plan_only:
            plan = plan_cross_app_seats(workflow, seat_profile=args.seat_profile)
            payload = _to_payload(plan)
            if as_json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                seat_count = payload.get("seat_count", payload.get("seats", "?"))
                print(f"PLAN OK profile={args.seat_profile} seats={seat_count}")
            return 0

        captures_dir = Path(args.captures_dir).expanduser()
        result = run_cross_app_workflow(
            workflow,
            captures_dir=captures_dir,
            seat_profile=args.seat_profile,
        )
        payload = _to_payload(result)
        exit_code = int(getattr(result, "exit_code", 0))
        if as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        elif exit_code == 0:
            steps = payload.get("steps_executed", payload.get("step_count", "?"))
            print(f"OK profile={args.seat_profile} steps={steps} captures_dir={captures_dir}")
        else:
            reason = payload.get("reason") or payload.get("error") or f"exit {exit_code}"
            print(f"FAIL (exit {exit_code}): {reason}", file=sys.stderr)
        return exit_code
    except InputPurityViolation as exc:
        return _emit_error(str(exc), exit_code=INPUT_PURITY_EXIT_CODE, as_json=as_json)
    except (PrivatePathViolationError, TypeError, ValueError, OSError, json.JSONDecodeError) as exc:
        return _emit_error(str(exc), exit_code=1, as_json=as_json)


COMMAND_SPEC = CommandSpec(
    name="gh-cross-app-run",
    help="Run or dry-run a live cross-app Ghost Hands workflow.",
    register_parser=register_parser,
    handler=cmd_gh_cross_app_run,
    group="ghost-hands",
)
