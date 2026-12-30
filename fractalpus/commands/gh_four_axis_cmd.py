"""Drop-in CLI command cell: ``fractalpus gh-four-axis``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.fabric_four_axis_proof import (
    DEFAULT_OPS_PER_SEAT,
    DEFAULT_TIERS,
    TierMetrics,
    evaluate_four_axis_proof,
    load_and_verify_proof_receipt,
    run_four_axis_proof,
    write_proof_receipt,
)


def _parse_tiers(raw: str) -> tuple[int, ...]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ValueError("At least one positive integer tier is required.")
    tiers: list[int] = []
    for part in parts:
        try:
            value = int(part)
        except ValueError as exc:
            raise ValueError(f"Invalid tier {part!r}; expected positive integer.") from exc
        if value <= 0:
            raise ValueError(f"Invalid tier {value}; tiers must be positive integers.")
        tiers.append(value)
    return tuple(tiers)


def _result_to_dict(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        return result
    if hasattr(result, "to_dict"):
        return dict(result.to_dict())
    return {"passed": bool(getattr(result, "passed", False))}


def _emit(payload: dict[str, Any], *, as_json: bool) -> int:
    passed = bool(payload.get("passed"))
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        status = "PASS" if passed else "FAIL"
        error = payload.get("error")
        if error:
            print(f"gh-four-axis {status}: {error}")
        else:
            tiers = payload.get("tiers")
            tier_count = len(tiers) if isinstance(tiers, (list, tuple)) else 0
            extra = f" tiers={tier_count}" if tier_count else ""
            sig_valid = payload.get("signature_valid")
            sig_part = f" signature_valid={sig_valid}" if sig_valid is not None else ""
            print(f"gh-four-axis {status}{extra}{sig_part}")
    return 0 if passed else 1


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-four-axis",
        help="Run, verify, and evaluate Ghost Hands four-axis scaling proof.",
    )
    action_parsers = parser.add_subparsers(dest="action", required=True)

    prove_p = action_parsers.add_parser(
        "prove",
        aliases=["benchmark"],
        help="Run the four-axis scaling proof across configurable concurrency tiers.",
    )
    prove_p.add_argument(
        "--tiers",
        type=str,
        default="1,16,64,200",
        help=f"Comma-separated positive integer tiers with no upper cap (default: 1,16,64,200; module default: {DEFAULT_TIERS}).",
    )
    prove_p.add_argument(
        "--ops-per-seat",
        type=int,
        default=DEFAULT_OPS_PER_SEAT,
        help=f"Operations per seat (default: {DEFAULT_OPS_PER_SEAT}).",
    )
    prove_p.add_argument(
        "--tile-count",
        type=int,
        default=8,
        help="Number of tiles per operation (default: 8).",
    )
    prove_p.add_argument(
        "--receipt-path",
        type=Path,
        default=None,
        help="Optional path to write the signed proof receipt.",
    )
    prove_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    verify_p = action_parsers.add_parser(
        "verify",
        help="Load and verify a signed four-axis proof receipt.",
    )
    verify_p.add_argument(
        "--receipt-path",
        type=Path,
        required=True,
        help="Path to the signed proof receipt to verify.",
    )
    verify_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    eval_p = action_parsers.add_parser(
        "evaluate",
        help="Evaluate four-axis proof criteria from a JSON file of tier metrics.",
    )
    eval_p.add_argument(
        "--input-path",
        type=Path,
        required=True,
        help="JSON file containing either a list of tier dicts or {'tiers': [...]}.",
    )
    eval_p.add_argument(
        "--receipt-path",
        type=Path,
        default=None,
        help="Optional path to write the signed proof receipt.",
    )
    eval_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    parser.set_defaults(func=cmd_gh_four_axis)
    return parser


def cmd_gh_four_axis(args: argparse.Namespace) -> int:
    action = args.action
    as_json = bool(args.json)

    if action in ("prove", "benchmark"):
        try:
            tiers = _parse_tiers(args.tiers)
        except ValueError as exc:
            return _emit({"passed": False, "error": str(exc)}, as_json=as_json)
        if args.ops_per_seat <= 0:
            return _emit(
                {"passed": False, "error": "--ops-per-seat must be a positive integer."},
                as_json=as_json,
            )
        if args.tile_count <= 0:
            return _emit(
                {"passed": False, "error": "--tile-count must be a positive integer."},
                as_json=as_json,
            )
        result = run_four_axis_proof(
            tiers=tiers,
            ops_per_seat=args.ops_per_seat,
            tile_count=args.tile_count,
        )
        if args.receipt_path is not None:
            write_proof_receipt(result, args.receipt_path)
        return _emit(_result_to_dict(result), as_json=as_json)

    if action == "verify":
        try:
            valid, reason, payload = load_and_verify_proof_receipt(args.receipt_path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return _emit(
                {"passed": False, "signature_valid": False, "error": str(exc)},
                as_json=as_json,
            )
        payload_dict = dict(payload) if isinstance(payload, dict) else {}
        passed = bool(valid) and bool(payload_dict.get("passed") is True)
        out = {
            **payload_dict,
            "signature_valid": bool(valid),
            "reason": reason,
            "passed": passed,
        }
        return _emit(out, as_json=as_json)

    if action == "evaluate":
        try:
            raw = json.loads(args.input_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return _emit({"passed": False, "error": str(exc)}, as_json=as_json)
        if isinstance(raw, list):
            tier_items = raw
        elif isinstance(raw, dict) and isinstance(raw.get("tiers"), list):
            tier_items = raw["tiers"]
        else:
            return _emit(
                {
                    "passed": False,
                    "error": "Input JSON must be a list of tier dicts or {'tiers': [...]}.",
                },
                as_json=as_json,
            )
        try:
            metrics = [TierMetrics.from_dict(item) for item in tier_items]
        except (KeyError, TypeError, ValueError) as exc:
            return _emit({"passed": False, "error": str(exc)}, as_json=as_json)
        result = evaluate_four_axis_proof(metrics)
        if args.receipt_path is not None:
            write_proof_receipt(result, args.receipt_path)
        return _emit(_result_to_dict(result), as_json=as_json)

    return _emit({"passed": False, "error": f"Unknown action: {action!r}"}, as_json=as_json)


COMMAND_SPEC = CommandSpec(
    name="gh-four-axis",
    help="Run, verify, and evaluate Ghost Hands four-axis scaling proof.",
    register_parser=register_parser,
    handler=cmd_gh_four_axis,
    group="ghost-hands",
)
