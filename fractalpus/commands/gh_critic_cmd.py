"""Drop-in CLI command cell: ``fractalpus gh-critic``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.multimodal_critic import (
    AntiHollowingError,
    evaluate_multimodal_av,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

DEFAULT_RUBRIC = "Verify visual mutation and non-silent audio output"


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--before-frame",
        type=Path,
        default=None,
        help="Path to the before-action PNG frame capture.",
    )
    parser.add_argument(
        "--after-frame",
        type=Path,
        default=None,
        help="Path to the after-action PNG frame capture.",
    )
    parser.add_argument(
        "--audio-clip",
        type=Path,
        default=None,
        help="Path to the captured PCM WAV audio clip.",
    )
    parser.add_argument(
        "--ring-dir",
        type=Path,
        default=None,
        help="Capture ring directory to auto-discover latest PNG pair and WAV clip.",
    )
    parser.add_argument(
        "--rubric",
        type=str,
        default=DEFAULT_RUBRIC,
        help=f"Evaluation rubric for the multimodal critic (default: {DEFAULT_RUBRIC!r}).",
    )
    parser.add_argument(
        "--require-audio",
        action="store_true",
        default=False,
        help="Fail closed if audio clip is missing or silent.",
    )
    parser.add_argument(
        "--no-require-visual-mutation",
        action="store_false",
        dest="require_visual_mutation",
        default=True,
        help="Do not fail closed when visual frames are missing or unchanged.",
    )
    parser.add_argument(
        "--live-s2",
        action="store_true",
        default=False,
        help="Invoke live OpenRouter Stage-2 multimodal critic when API key is available.",
    )
    parser.add_argument(
        "--live-jev",
        action="store_true",
        default=False,
        help="Probe live hosted Jev Vision API configuration when JEV_API_KEY is set.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=False,
        help="Emit the multimodal critic report as JSON to stdout.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Custom output path for the multimodal critic receipt JSON.",
    )


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-critic",
        help="Run the multimodal A/V frame-diff and audio forensics critic.",
    )
    _add_arguments(p)
    p.set_defaults(func=cmd_gh_critic)
    return p


def _format_human(payload: dict[str, Any]) -> str:
    lines = [
        f"Multimodal A/V Critic Verdict: {payload.get('verdict', 'unknown')}",
        (
            f"Scores: visual={payload.get('visual_score')} "
            f"audio={payload.get('audio_score')} "
            f"motion_delta={payload.get('motion_delta_score')}"
        ),
        f"Receipt SHA256: {payload.get('receipt_sha256', '')}",
    ]
    receipt_path = payload.get("receipt_path")
    if receipt_path:
        lines.append(f"Receipt Path: {receipt_path}")

    frame_diff = payload.get("frame_diff")
    if isinstance(frame_diff, dict):
        lines.append(
            f"Frame Diff: ratio={frame_diff.get('diff_ratio')} "
            f"mean_abs={frame_diff.get('mean_abs_diff')} "
            f"frozen={frame_diff.get('is_frozen')} "
            f"blank_after={frame_diff.get('is_blank_after')}"
        )

    audio = payload.get("audio_forensics")
    if isinstance(audio, dict):
        lines.append(
            f"Audio Forensics: duration_s={audio.get('duration_s')} "
            f"rms_dbfs={audio.get('rms_dbfs')} "
            f"silent={audio.get('is_silent')} "
            f"clipping={audio.get('clipping_detected')}"
        )

    defects = payload.get("defects")
    if isinstance(defects, list) and defects:
        lines.append("Defects:")
        for defect in defects:
            lines.append(f"  - {defect}")

    return "\n".join(lines)


def cmd_gh_critic(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "as_json", False))
    try:
        report = evaluate_multimodal_av(
            before_frame=getattr(args, "before_frame", None),
            after_frame=getattr(args, "after_frame", None),
            audio_clip=getattr(args, "audio_clip", None),
            ring_dir=getattr(args, "ring_dir", None),
            rubric=str(getattr(args, "rubric", DEFAULT_RUBRIC)),
            require_visual_mutation=bool(getattr(args, "require_visual_mutation", True)),
            require_audio=bool(getattr(args, "require_audio", False)),
            live_jev=bool(getattr(args, "live_jev", False)),
            live_s2=bool(getattr(args, "live_s2", False)),
            output_path=getattr(args, "output", None),
        )
    except (
        AntiHollowingError,
        PrivatePathViolationError,
        OSError,
        ValueError,
        RuntimeError,
    ) as exc:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                    indent=2,
                )
            )
        else:
            print(
                f"gh-critic failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
        return 1

    payload = report.to_dict()
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(_format_human(payload))

    verdict = str(getattr(report, "verdict", "")).lower()
    if verdict == "pass":
        return 0
    if verdict == "escalate":
        return 2
    return 1


COMMAND_SPEC = CommandSpec(
    name="gh-critic",
    help="Run the multimodal A/V frame-diff and audio forensics critic.",
    register_parser=register_parser,
    handler=cmd_gh_critic,
    group="diagnostics",
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus gh-critic",
        description="Run the multimodal A/V frame-diff and audio forensics critic.",
    )
    _add_arguments(parser)
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    return cmd_gh_critic(args)


if __name__ == "__main__":
    raise SystemExit(main())
