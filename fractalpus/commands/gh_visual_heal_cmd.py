"""Drop-in CLI command cell: ``fractalpus gh-visual-heal``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.live_visual_self_correction import (
    Box,
    InputPurityViolation,
    LiveVisualSelfCorrector,
    run_visual_heal_scenario,
)

DEFAULT_CAPTURES_DIR = Path(".ops") / "captures"
CONVERGED_STATUSES = frozenset({"healthy", "converged_s0", "converged_jev_vision"})


def _parse_expected_box(raw: str) -> Box:
    parts = [part.strip() for part in raw.split(",")]
    if len(parts) != 4:
        raise ValueError(f"--expected-box must have 4 comma-separated ints (x,y,w,h), got: {raw!r}")
    values = tuple(int(part) for part in parts)
    return Box.from_xywh(values)


def _emit_payload(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        status = payload.get("status", "unknown")
        stage = payload.get("stage_used", "none")
        attempts = payload.get("attempts", 0)
        cost = payload.get("cost_usd", 0.0)
        reason = payload.get("reason", "")
        print(f"{status} stage={stage} attempts={attempts} cost_usd={cost:.6f} {reason}".strip())


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-visual-heal",
        help="Run Ghost Hands live visual-motor self-correction & drift recovery loop.",
    )
    parser.add_argument(
        "--scenario",
        default=None,
        help="Optional path to JSON recovery scenario file.",
    )
    parser.add_argument(
        "--pre",
        default=None,
        help="Optional pre-action PNG capture path.",
    )
    parser.add_argument(
        "--post",
        default=None,
        help="Optional post-action PNG capture path.",
    )
    parser.add_argument(
        "--expected-box",
        default=None,
        help="Optional expected target box as x,y,w,h for --pre/--post mode.",
    )
    parser.add_argument(
        "--backend",
        default="sendinput",
        help="Hardware input backend name (default: sendinput).",
    )
    parser.add_argument(
        "--captures-dir",
        default=str(DEFAULT_CAPTURES_DIR),
        help=f"Directory for local captures (default: {DEFAULT_CAPTURES_DIR}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON result payload.",
    )
    parser.set_defaults(func=cmd_gh_visual_heal)
    return parser


def cmd_gh_visual_heal(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    captures_dir = Path(args.captures_dir).expanduser()

    try:
        if args.scenario:
            scenario_path = Path(args.scenario).expanduser()
            scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
            if not isinstance(scenario, dict):
                raise ValueError("Scenario JSON must be an object.")
            if args.backend:
                scenario.setdefault("backend", args.backend)
            result = run_visual_heal_scenario(scenario, base_dir=scenario_path.parent)
        elif args.pre and args.post:
            pre_path = Path(args.pre).expanduser()
            if not pre_path.is_absolute() and not pre_path.exists():
                pre_path = captures_dir / pre_path
            post_path = Path(args.post).expanduser()
            if not post_path.is_absolute() and not post_path.exists():
                post_path = captures_dir / post_path
            if args.expected_box:
                expected_box = _parse_expected_box(args.expected_box)
            else:
                expected_box = Box(0, 0, 100, 100)
            corrector = LiveVisualSelfCorrector(backend=args.backend)
            result = corrector.heal(
                pre_png=pre_path,
                post_png=post_path,
                expected_box=expected_box,
            )
        else:
            raise ValueError("Provide either --scenario <path> or both --pre <png> and --post <png>.")
    except InputPurityViolation as exc:
        payload = {
            "status": "rejected_purity_violation",
            "exit_code": INPUT_PURITY_EXIT_CODE,
            "violations": list(exc.violations),
            "reason": str(exc),
        }
        if as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(
                f"FAIL (exit {INPUT_PURITY_EXIT_CODE}) rejected_purity_violation: {exc}",
                file=sys.stderr,
            )
        return INPUT_PURITY_EXIT_CODE
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        payload = {
            "status": "error",
            "exit_code": 1,
            "reason": str(exc),
        }
        if as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"FAIL (exit 1): {exc}", file=sys.stderr)
        return 1

    payload = result.to_dict()
    _emit_payload(payload, as_json=as_json)

    if result.status == "rejected_purity_violation" or result.exit_code == INPUT_PURITY_EXIT_CODE:
        return INPUT_PURITY_EXIT_CODE
    if result.status in CONVERGED_STATUSES and result.exit_code == 0:
        return 0
    return 1


COMMAND_SPEC = CommandSpec(
    name="gh-visual-heal",
    help="Run Ghost Hands live visual-motor self-correction & drift recovery loop.",
    register_parser=register_parser,
    handler=cmd_gh_visual_heal,
    group="ghost-hands",
)
