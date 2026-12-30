"""Drop-in CLI command cell: ``fractalpus gh-final-cut-gate``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.final_cut_av_gate import evaluate_final_cut


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-final-cut-gate",
        help="Run the unified Final Cut A/V sync, video, audio, and purity receipt gate.",
    )
    sub = parser.add_subparsers(dest="final_cut_gate_action", required=True)

    p_check = sub.add_parser(
        "check",
        help="Evaluate a video/frame directory, WAV audio file, and purity receipt chain.",
    )
    p_check.add_argument("video_path", help="Path to a frame-sequence directory or video file.")
    p_check.add_argument("--audio", required=True, help="Path to the PCM WAV audio file.")
    p_check.add_argument("--purity-receipt", required=True, help="Path to the purity receipt JSON file.")
    p_check.add_argument("--fps", type=float, default=24.0, help="Effective video frame rate (default: 24.0).")
    p_check.add_argument(
        "--max-drift-ms",
        type=float,
        default=100.0,
        help="Maximum allowed A/V duration drift in milliseconds (default: 100.0).",
    )
    p_check.add_argument(
        "--verification-tier",
        choices=("unit_verified", "live_verified"),
        default="unit_verified",
        help="Verification tier recorded in the verdict (default: unit_verified).",
    )
    p_check.add_argument("--json", action="store_true", help="Emit machine-readable JSON verdict.")

    parser.set_defaults(func=cmd_gh_final_cut_gate)
    return parser


def cmd_gh_final_cut_gate(args: argparse.Namespace) -> int:
    action = getattr(args, "final_cut_gate_action", "")
    if action != "check":
        print(f"Unknown gh-final-cut-gate action: {action}", file=sys.stderr)
        return 2

    verdict = evaluate_final_cut(
        Path(args.video_path).expanduser(),
        Path(args.audio).expanduser(),
        Path(args.purity_receipt).expanduser(),
        fps=args.fps,
        max_drift_ms=args.max_drift_ms,
        verification_tier=args.verification_tier,
    )
    if args.json:
        print(json.dumps(verdict.to_dict(), indent=2, sort_keys=True))
    elif verdict.passed:
        drift_str = (
            "n/a" if verdict.measured_av_drift_ms is None else f"{verdict.measured_av_drift_ms:.2f}ms"
        )
        print(
            f"PASS tier={verdict.verification_tier} drift={drift_str} "
            f"entries={verdict.purity_summary.get('entry_count', 0)}"
        )
    else:
        print(
            f"FAIL_CLOSED (exit {verdict.exit_code}) tier={verdict.verification_tier} "
            f"reasons={','.join(verdict.failure_reasons)}",
            file=sys.stderr,
        )
    return verdict.exit_code


COMMAND_SPEC = CommandSpec(
    name="gh-final-cut-gate",
    help="Unified Final Cut A/V sync, video coherence, spectral audio, and purity receipt gate.",
    register_parser=register_parser,
    handler=cmd_gh_final_cut_gate,
    group="ghost-hands",
)
