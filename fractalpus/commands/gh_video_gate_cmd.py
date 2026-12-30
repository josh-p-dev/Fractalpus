"""Drop-in CLI command cell: ``fractalpus gh-video-gate``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.video_coherence_gate import (
    VideoCoherenceReceipt,
    analyze_video_coherence,
)

VIDEO_COHERENCE_EXIT_CODE = 2


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-video-gate",
        help="Run deterministic frame-by-frame visual coherence gating on Ghost Hands recordings.",
    )
    gate_sub = parser.add_subparsers(dest="video_gate_subcommand", required=True)

    check_p = gate_sub.add_parser(
        "check",
        help="Analyze a frame directory or video file and fail closed on visual coherence violations.",
    )
    check_p.add_argument(
        "path",
        help="Path to a frame-sequence directory or video file.",
    )
    check_p.add_argument(
        "--cursor-hud",
        default=None,
        help="Optional path to a cursor-HUD JSON trajectory file.",
    )
    check_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON coherence receipt.",
    )
    check_p.set_defaults(func=cmd_check)

    inspect_p = gate_sub.add_parser(
        "inspect-frames",
        help="Inspect per-frame metrics and continuity summary for a frame directory.",
    )
    inspect_p.add_argument(
        "dir",
        help="Path to a frame-sequence directory.",
    )
    inspect_p.add_argument(
        "--cursor-hud",
        default=None,
        help="Optional path to a cursor-HUD JSON trajectory file.",
    )
    inspect_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON including per-frame metrics.",
    )
    inspect_p.set_defaults(func=cmd_inspect_frames)

    report_p = gate_sub.add_parser(
        "report",
        help="Render a coherence report from a saved receipt JSON or by analyzing a target path.",
    )
    report_p.add_argument(
        "path",
        help="Path to a saved receipt .json file, frame directory, or video file.",
    )
    report_p.add_argument(
        "--cursor-hud",
        default=None,
        help="Optional path to a cursor-HUD JSON trajectory file (used when analyzing a target path).",
    )
    report_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON coherence report.",
    )
    report_p.set_defaults(func=cmd_report)

    parser.set_defaults(func=cmd_gh_video_gate)
    return parser


def _format_summary_line(receipt: VideoCoherenceReceipt) -> str:
    return (
        f"{receipt.verdict} source={receipt.source_name} "
        f"frames={receipt.frame_count} "
        f"black_ratio={receipt.black_frame_ratio:.3f} "
        f"frozen_ratio={receipt.frozen_frame_ratio:.3f} "
        f"continuity={receipt.motion_continuity_score:.3f} "
        f"tear_spikes={len(receipt.tear_spike_indices)}"
    )


def _render_human_report(payload: dict[str, Any]) -> str:
    verdict = payload.get("verdict", "PASS" if payload.get("passed") else "FAIL")
    lines = [
        f"Video Coherence Report: {verdict}",
        f"  Source: {payload.get('source_name', 'unknown')} ({payload.get('source_kind', 'unknown')})",
        f"  Frames: {payload.get('frame_count', 0)}",
        f"  Black frame ratio: {float(payload.get('black_frame_ratio', 0.0)):.3f} (longest run: {payload.get('longest_black_run', 0)})",
        f"  Frozen frame ratio: {float(payload.get('frozen_frame_ratio', 0.0)):.3f} (longest run: {payload.get('longest_frozen_run', 0)})",
        f"  Motion continuity score: {float(payload.get('motion_continuity_score', 0.0)):.3f} (mean energy: {float(payload.get('mean_motion_energy', 0.0)):.3f})",
        f"  Tear spikes: {payload.get('tear_spike_indices', [])}",
    ]
    cursor_hud = payload.get("cursor_hud")
    if isinstance(cursor_hud, dict):
        lines.append(
            f"  Cursor HUD: points={cursor_hud.get('points_checked', 0)} "
            f"max_step_px={float(cursor_hud.get('max_step_px', 0.0)):.1f} "
            f"teleports={len(cursor_hud.get('teleport_anomalies', []))}"
        )
    reasons = payload.get("failure_reasons") or []
    if reasons:
        lines.append(f"  Failure reasons: {', '.join(str(r) for r in reasons)}")
    return "\n".join(lines)


def cmd_check(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser()
    cursor_hud = Path(args.cursor_hud).expanduser() if args.cursor_hud else None
    receipt = analyze_video_coherence(target, cursor_hud_path=cursor_hud)
    payload = receipt.to_dict(include_frames=False)

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif receipt.passed:
        print(_format_summary_line(receipt))
    else:
        print(
            f"{_format_summary_line(receipt)} reasons={','.join(receipt.failure_reasons)}",
            file=sys.stderr,
        )

    return 0 if receipt.passed else VIDEO_COHERENCE_EXIT_CODE


def cmd_inspect_frames(args: argparse.Namespace) -> int:
    target = Path(args.dir).expanduser()
    cursor_hud = Path(args.cursor_hud).expanduser() if getattr(args, "cursor_hud", None) else None
    receipt = analyze_video_coherence(target, cursor_hud_path=cursor_hud)
    payload = receipt.to_dict(include_frames=True)

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        stream = sys.stdout if receipt.passed else sys.stderr
        print(_format_summary_line(receipt), file=stream)
        for frame in receipt.frames:
            flags = []
            if frame.is_black:
                flags.append("BLACK")
            if frame.is_frozen:
                flags.append("FROZEN")
            if frame.is_tear_spike:
                flags.append("TEAR")
            flag_str = ",".join(flags) if flags else "OK"
            print(
                f"  [{frame.frame_index:03d}] {frame.filename} "
                f"{frame.width}x{frame.height} "
                f"luma={frame.mean_luminance:.1f} var={frame.luminance_variance:.1f} "
                f"mad={frame.mad_from_prev:.2f} dhash_dist={frame.dhash_distance_from_prev} "
                f"[{flag_str}]",
                file=stream,
            )

    return 0 if receipt.passed else VIDEO_COHERENCE_EXIT_CODE


def cmd_report(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser()
    if target.is_file() and target.suffix.lower() == ".json":
        payload = json.loads(target.read_text(encoding="utf-8"))
        passed = bool(payload.get("passed", False))
    else:
        cursor_hud = Path(args.cursor_hud).expanduser() if args.cursor_hud else None
        receipt = analyze_video_coherence(target, cursor_hud_path=cursor_hud)
        payload = receipt.to_dict(include_frames=False)
        passed = receipt.passed

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        stream = sys.stdout if passed else sys.stderr
        print(_render_human_report(payload), file=stream)

    return 0 if passed else VIDEO_COHERENCE_EXIT_CODE


def cmd_gh_video_gate(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "video_gate_subcommand", None)
    if subcmd == "check":
        return cmd_check(args)
    if subcmd == "inspect-frames":
        return cmd_inspect_frames(args)
    if subcmd == "report":
        return cmd_report(args)
    print("Usage: fractalpus gh-video-gate {check,inspect-frames,report} ...", file=sys.stderr)
    return VIDEO_COHERENCE_EXIT_CODE


COMMAND_SPEC = CommandSpec(
    name="gh-video-gate",
    help="Run deterministic frame-by-frame visual coherence gating on Ghost Hands recordings.",
    register_parser=register_parser,
    handler=cmd_gh_video_gate,
    group="ghost-hands",
)
