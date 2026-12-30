"""Drop-in CLI command cell: ``fractalpus gh-av-delta``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.live_av_delta_verifier import verify_multimodal_av_delta


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-av-delta",
        help="Verify multimodal A/V & behavioral deltas between baseline and candidate run bundles.",
    )
    parser.add_argument(
        "--candidate",
        required=True,
        help="Path to candidate capture bundle directory.",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        help="Optional path to baseline capture bundle directory.",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Optional path to write the JSON report.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON report to stdout.",
    )
    parser.add_argument(
        "--strict-purity",
        action="store_true",
        help="Enable strict purity auditing on capture receipts.",
    )
    parser.add_argument(
        "--verification-level",
        choices=("unit_verified", "live_verified"),
        default="unit_verified",
        help="Verification level label recorded in the report.",
    )
    parser.set_defaults(func=cmd_gh_av_delta)
    return parser


def cmd_gh_av_delta(args: argparse.Namespace) -> int:
    candidate_dir = Path(args.candidate).expanduser()
    baseline_dir = Path(args.baseline).expanduser() if args.baseline else None
    report = verify_multimodal_av_delta(
        candidate_dir,
        baseline_dir=baseline_dir,
        strict_purity=bool(args.strict_purity),
        verification_level=args.verification_level,
    )
    payload_json = json.dumps(report.to_dict(), indent=2, sort_keys=True)

    if args.out:
        out_path = Path(args.out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload_json, encoding="utf-8")

    if args.json:
        print(payload_json)
    else:
        delta = report.delta
        verdict = "PASS" if report.passed else "FAIL"
        summary = (
            f"{verdict} exit_code={report.exit_code} "
            f"delta_success_rate={delta.delta_success_rate} "
            f"delta_frame_coherence={delta.delta_frame_coherence} "
            f"delta_audio_rms_dbfs={delta.delta_audio_rms_dbfs} "
            f"delta_wall_clock_ms={delta.delta_wall_clock_ms} "
            f"purity_passed={delta.purity_passed}"
        )
        if report.regression_reasons:
            summary += f" reasons={','.join(report.regression_reasons)}"
        stream = sys.stdout if report.passed else sys.stderr
        print(summary, file=stream)

    return int(report.exit_code)


COMMAND_SPEC = CommandSpec(
    name="gh-av-delta",
    help="Verify multimodal A/V & behavioral deltas between run bundles.",
    register_parser=register_parser,
    handler=cmd_gh_av_delta,
    group="ghost-hands",
)
