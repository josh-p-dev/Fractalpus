"""Cellular CLI command: ``fractalpus gh-av-showcase``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.live_av_showcase_bundle import (
    AUDIO_QUALITY_GATE_EXIT_CODE,
    DEFAULT_OUTPUT_DIR,
    INPUT_PURITY_EXIT_CODE,
    assemble_live_av_showcase_bundle,
    inspect_av_showcase_manifest,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def _build_parser(prog: str = "fractalpus gh-av-showcase") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Assemble and verify live Ghost Hands A/V showcase proof bundles.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--assemble",
        action="store_true",
        help="Assemble a new signed A/V showcase proof bundle.",
    )
    mode.add_argument(
        "--verify",
        metavar="MANIFEST_PATH",
        default=None,
        help="Verify an existing A/V showcase manifest and its artifact SHA-256 hashes.",
    )
    parser.add_argument(
        "--video",
        default=None,
        help="Path to an existing video file (MP4/WebM/MKV) to include in the bundle.",
    )
    parser.add_argument(
        "--frames-dir",
        default=None,
        help="Directory containing sequential PNG capture frames to verify and mux.",
    )
    parser.add_argument(
        "--audio",
        default=None,
        help="Path to the audio file (WAV) to validate and mux.",
    )
    parser.add_argument(
        "--receipts-dir",
        default=None,
        help="Directory containing sealed SHA-256 hardware-input purity receipts.",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help=(
            "Output directory for the showcase bundle (must pass Hard Privacy Rail; "
            f"default: {DEFAULT_OUTPUT_DIR})."
        ),
    )
    parser.add_argument(
        "--fps",
        type=int,
        default=24,
        help="Frame rate when muxing from --frames-dir (default: 24).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Mark this run as a live hardware proof (Honesty Ladder provenance).",
    )
    parser.add_argument(
        "--run-jev-vision",
        action="store_true",
        help="Attempt hosted Jev Vision inspection when configured.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output.",
    )
    return parser


def _emit_error(message: str, *, exit_code: int, as_json: bool, error_type: str = "Error") -> int:
    if as_json:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": message,
                    "error_type": error_type,
                    "exit_code": exit_code,
                },
                indent=2,
            )
        )
    else:
        print(f"Error: {message}", file=sys.stderr)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    if args.verify is not None:
        try:
            report = inspect_av_showcase_manifest(args.verify)
        except PrivatePathViolationError as exc:
            return _emit_error(
                str(exc),
                exit_code=2,
                as_json=args.json,
                error_type="PrivatePathViolationError",
            )
        except (ValueError, FileNotFoundError) as exc:
            return _emit_error(
                str(exc),
                exit_code=1,
                as_json=args.json,
                error_type=type(exc).__name__,
            )

        ok = bool(report.get("ok", False))
        if args.json:
            print(json.dumps(report, indent=2, default=str))
        else:
            print(f"Manifest     : {args.verify}")
            print(f"Verified     : {ok}")
            reasons = report.get("reasons") or report.get("errors") or []
            if reasons:
                print(f"Reasons      : {', '.join(str(r) for r in reasons)}")
        return 0 if ok else 1

    # --assemble mode
    if not args.audio:
        return _emit_error("--assemble requires --audio", exit_code=2, as_json=args.json)
    if not args.receipts_dir:
        return _emit_error("--assemble requires --receipts-dir", exit_code=2, as_json=args.json)
    if not args.video and not args.frames_dir:
        return _emit_error(
            "--assemble requires at least one of --video or --frames-dir",
            exit_code=2,
            as_json=args.json,
        )

    try:
        result = assemble_live_av_showcase_bundle(
            audio_path=args.audio,
            receipts_dir=args.receipts_dir,
            output_dir=args.output_dir,
            video_path=args.video,
            frames_dir=args.frames_dir,
            fps=int(args.fps),
            live=bool(args.live),
            run_jev_vision=bool(args.run_jev_vision),
        )
    except PrivatePathViolationError as exc:
        return _emit_error(
            str(exc),
            exit_code=2,
            as_json=args.json,
            error_type="PrivatePathViolationError",
        )
    except ValueError as exc:
        return _emit_error(
            str(exc),
            exit_code=2,
            as_json=args.json,
            error_type="ValueError",
        )
    except (OSError, RuntimeError) as exc:
        return _emit_error(
            str(exc),
            exit_code=1,
            as_json=args.json,
            error_type=type(exc).__name__,
        )

    exit_code = int(result.get("exit_code", 0 if result.get("ok") else 1))
    if exit_code not in (0, 1, 2, INPUT_PURITY_EXIT_CODE, AUDIO_QUALITY_GATE_EXIT_CODE):
        exit_code = 1

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(f"OK               : {result.get('ok', False)}")
        print(f"Status           : {result.get('status', 'unknown')}")
        print(f"Exit code        : {exit_code}")
        print(f"Manifest path    : {result.get('manifest_path', '')}")
        reasons = result.get("reasons") or []
        if reasons:
            print(f"Reasons          : {', '.join(str(r) for r in reasons)}")

    return exit_code


def _dispatch_gh_av_showcase(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_av_showcase(args: argparse.Namespace) -> int:
    return _dispatch_gh_av_showcase(list(getattr(args, "gh_av_showcase_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-av-showcase",
        add_help=False,
        help="Assemble and verify live Ghost Hands A/V showcase proof bundles.",
    )
    p.add_argument("gh_av_showcase_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_av_showcase)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-av-showcase",
    help="Assemble and verify live Ghost Hands A/V showcase proof bundles.",
    register_parser=register_parser,
    handler=cmd_gh_av_showcase,
    passthrough=True,
    dispatch=_dispatch_gh_av_showcase,
    group="ghost-hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
