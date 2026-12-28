"""Self-registering cellular CLI command: ``fractalpus crystallize``.

Usage:
    fractalpus crystallize --traces <path> [--json] [--min-occurrences N]
        [--act-threshold F] [--hold-threshold F] [--e-value-threshold F]
        [--offline] [--out-dir <path>] [--promote]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.smartscripts.taste_sauce_crystallizer import (
    DEFAULT_ACT_THRESHOLD,
    DEFAULT_E_VALUE_THRESHOLD,
    DEFAULT_HOLD_THRESHOLD,
    DEFAULT_MIN_OCCURRENCES,
    DEFAULT_TRACES_PATH,
    crystallize_traces,
)


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        if isinstance(payload, dict):
            for k, v in payload.items():
                print(f"{k}: {v}")
        else:
            print(payload)


def cmd_crystallize(args: argparse.Namespace) -> int:
    """Execute the 4-Rung Taste-the-Sauce Crystallizer CLI."""
    traces_path = Path(args.traces)
    if not traces_path.exists():
        _emit(
            {"status": "error", "error": f"Traces file not found: {traces_path}"},
            as_json=bool(args.json),
        )
        return 2

    try:
        report = crystallize_traces(
            traces_path,
            min_occurrences=int(args.min_occurrences),
            act_threshold=float(args.act_threshold),
            hold_threshold=float(args.hold_threshold),
            e_value_threshold=float(args.e_value_threshold),
            offline=bool(args.offline),
            out_dir=args.out_dir,
            promote=bool(args.promote),
        )
    except (ValueError, FileNotFoundError) as exc:
        _emit({"status": "error", "error": str(exc)}, as_json=bool(args.json))
        return 2

    payload = report.to_dict()
    if args.json:
        _emit(payload, as_json=True)
    else:
        print(
            f"Crystallized {report.portals_compiled} portal(s) from {report.traces_source} "
            f"(auto_promoted={report.auto_promoted_count}, held={report.held_count})"
        )
        for portal in report.portals:
            ver = portal["verification"]
            print(
                f"  - {portal['motif_key']} (occ={portal['occurrences']}): "
                f"status={ver['promotion_status']} e_value={ver['e_value']}"
            )
    return 0


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "crystallize",
        help="4-Rung Taste-the-Sauce Crystallizer & Jev 1.16 Semantic Boundary Portal Compiler.",
    )
    p.add_argument(
        "--traces",
        default=str(DEFAULT_TRACES_PATH),
        help="Path to cognitive traces JSONL file (default: .ops/cognitive_traces.jsonl).",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    p.add_argument(
        "--min-occurrences",
        type=int,
        default=DEFAULT_MIN_OCCURRENCES,
        help="Minimum repeated occurrences of a motif to crystallize (default: 2).",
    )
    p.add_argument(
        "--act-threshold",
        type=float,
        default=DEFAULT_ACT_THRESHOLD,
        help="ConformalGate act threshold in (hold_threshold, 1.0] (default: 0.80).",
    )
    p.add_argument(
        "--hold-threshold",
        type=float,
        default=DEFAULT_HOLD_THRESHOLD,
        help="ConformalGate hold threshold in [0.0, act_threshold) (default: 0.40).",
    )
    p.add_argument(
        "--e-value-threshold",
        type=float,
        default=DEFAULT_E_VALUE_THRESHOLD,
        help="Sequential e-value floor for auto-promotion (>= 20.0, default: 20.0).",
    )
    p.add_argument(
        "--offline",
        action="store_true",
        help="Use offline structural AST/schema determinism fallback instead of hosted Jev.",
    )
    p.add_argument(
        "--out-dir",
        default=None,
        help="Optional directory to export compiled portal JSON manifests.",
    )
    p.add_argument(
        "--promote",
        action="store_true",
        help="Mark verified portals (e_value >= threshold, full canonical equivalence) as promoted.",
    )
    p.set_defaults(func=cmd_crystallize)
    return p


COMMAND_SPEC = CommandSpec(
    name="crystallize",
    help="4-Rung Taste-the-Sauce Crystallizer & Jev 1.16 Semantic Boundary Portal Compiler.",
    register_parser=register_parser,
    handler=cmd_crystallize,
    group="automation",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus crystallize")
    sub = parser.add_subparsers(dest="cmd", required=True)
    register_parser(sub)
    ns = parser.parse_args(["crystallize", *(argv or sys.argv[1:])])
    return cmd_crystallize(ns)
