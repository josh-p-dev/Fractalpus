"""Drop-in CLI command cell: ``fractalpus gh-crystallize``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolation,
)
from fractalpus.ghost_hands.motor_crystallizer import (
    DEFAULT_MIN_OCCURRENCES,
    DEFAULT_OUT_DIR,
    DEFAULT_WAL_PATH,
    MotorCrystallizer,
    verify_skill_seal,
)


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-crystallize",
        help="Auto-graduate repeated Canon Law 1 verified trajectories into sealed SmartScript v2 skills.",
    )
    parser.add_argument(
        "--wal",
        default=str(DEFAULT_WAL_PATH),
        help=f"Path to trajectory JSONL WAL (default: {DEFAULT_WAL_PATH}).",
    )
    parser.add_argument(
        "--out-dir",
        default=str(DEFAULT_OUT_DIR),
        help=f"Directory for graduated SmartScript v2 skills (default: {DEFAULT_OUT_DIR}).",
    )
    parser.add_argument(
        "--min-occurrences",
        type=int,
        default=DEFAULT_MIN_OCCURRENCES,
        help=f"Minimum repeated verified trajectories to graduate a skill (default: {DEFAULT_MIN_OCCURRENCES}).",
    )
    parser.add_argument(
        "--skill-id",
        default=None,
        help="Optional skill_id filter.",
    )
    parser.add_argument(
        "--verify-seal",
        default=None,
        help="Optional path to a sealed SmartScript v2 JSON file to verify its SHA-256 seal.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.set_defaults(func=cmd_gh_crystallize)
    return parser


def _handle_verify_seal(seal_path_str: str, *, as_json: bool) -> int:
    seal_path = Path(seal_path_str).expanduser()
    if not seal_path.is_file():
        payload = {"ok": False, "error": f"Skill file not found: {seal_path}"}
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"error: {payload['error']}", file=sys.stderr)
        return 1
    try:
        skill_data = json.loads(seal_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        payload = {"ok": False, "error": f"Failed to parse skill JSON '{seal_path}': {exc}"}
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"error: {payload['error']}", file=sys.stderr)
        return 1
    valid = verify_skill_seal(skill_data)
    payload = {
        "ok": valid,
        "skill_path": str(seal_path),
        "skill_id": skill_data.get("skill_id") if isinstance(skill_data, dict) else None,
        "content_sha256": skill_data.get("content_sha256") if isinstance(skill_data, dict) else None,
    }
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"seal_valid={valid} skill_path={seal_path}")
    return 0 if valid else 1


def cmd_gh_crystallize(args: argparse.Namespace) -> int:
    if args.verify_seal:
        return _handle_verify_seal(args.verify_seal, as_json=bool(args.json))

    try:
        result = MotorCrystallizer(
            wal_path=Path(args.wal).expanduser(),
            out_dir=Path(args.out_dir).expanduser(),
            min_occurrences=int(args.min_occurrences),
        ).crystallize(skill_id=args.skill_id, write=True)
    except InputPurityViolation as exc:
        payload = {
            "ok": False,
            "exit_code": INPUT_PURITY_EXIT_CODE,
            "error": str(exc),
            "verdict": exc.verdict.to_dict(),
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return INPUT_PURITY_EXIT_CODE
    except ValueError as exc:
        payload = {"ok": False, "error": str(exc)}
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    payload = result.to_dict()
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"graduated={len(result.graduated_skills)} "
            f"verified={result.verified_trajectories}/{result.total_trajectories} "
            f"out_dir={args.out_dir}"
        )
    return 0


COMMAND_SPEC = CommandSpec(
    name="gh-crystallize",
    help="Crystallize repeated verified hardware-input trajectories into sealed SmartScript v2 skills.",
    register_parser=register_parser,
    handler=cmd_gh_crystallize,
    group="ghost-hands",
)
