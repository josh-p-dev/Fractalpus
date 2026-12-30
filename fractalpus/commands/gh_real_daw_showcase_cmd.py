"""Cellular CLI command: ``fractalpus gh-real-daw-showcase``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.real_daw_showcase_driver import (
    DEFAULT_DISPLAY,
    DEFAULT_DOCKER_IMAGE,
    DEFAULT_DURATION_S,
    DEFAULT_OUTPUT_DIR,
    INPUT_PURITY_EXIT_CODE,
    InputPurityViolationError,
    PrivatePathViolationError,
    assemble_real_daw_showcase,
    build_real_daw_action_plan,
    run_real_daw_docker_seat,
    verify_orchestral_wav_quality,
    verify_real_daw_showcase_manifest,
)


def _build_parser(prog: str = "fractalpus gh-real-daw-showcase") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Canon Law 1 real DAW (LMMS/REAPER) showcase driver & verifier.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true", help="Print validated real DAW action plan.")
    mode.add_argument("--verify-wav", metavar="PATH", help="Verify orchestral WAV multi-band spectral quality.")
    mode.add_argument("--assemble", "--mux", dest="assemble", action="store_true", help="Assemble & seal showcase manifest.")
    mode.add_argument("--verify-manifest", metavar="PATH", help="Cryptographically verify showcase_manifest.json.")
    mode.add_argument("--run-live-seat", action="store_true", help="Run real DAW Docker Xvfb/XTest seat.")

    parser.add_argument("--daw", default="lmms", choices=("lmms", "reaper"), help="Target real DAW (default: lmms).")
    parser.add_argument("--duration-s", type=float, default=DEFAULT_DURATION_S, help=f"Score duration in seconds (default: {DEFAULT_DURATION_S}).")
    parser.add_argument("--display", type=int, default=DEFAULT_DISPLAY, help=f"Isolated X11 display >= 2 (default: {DEFAULT_DISPLAY}).")
    parser.add_argument("--wm-class", default=None, help="Optional X11 WM_CLASS string to verify.")
    parser.add_argument("--image", default=DEFAULT_DOCKER_IMAGE, help=f"Docker image tag (default: {DEFAULT_DOCKER_IMAGE}).")
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR), help=f"Private output dir (default: {DEFAULT_OUTPUT_DIR}).")
    parser.add_argument("--audio", help="Path to exported WAV audio for --assemble/--mux.")
    parser.add_argument("--video", default=None, help="Optional input video path for --assemble/--mux.")
    parser.add_argument("--frames-dir", default=None, help="Optional frames directory for --assemble/--mux.")
    parser.add_argument("--receipts-dir", help="Path to capture/receipts directory for purity audit.")
    parser.add_argument("--fps", type=int, default=24, help="Mux frame rate (default: 24).")
    parser.add_argument("--run-jev-vision", action="store_true", help="Attach hosted jev-1.16.0 Vision receipt.")
    parser.add_argument("--live", action="store_true", help="Mark assembly as live run.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    return parser


def _emit(payload: dict, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, default=str))
        return
    for key, val in payload.items():
        if isinstance(val, (list, dict)):
            print(f"{key:<24}: {len(val)} item(s)")
        else:
            print(f"{key:<24}: {val}")


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        if args.verify_wav:
            result = verify_orchestral_wav_quality(args.verify_wav)
            _emit(result, as_json=args.json)
            return int(result.get("exit_code", 0 if result.get("ok") else 1))

        if args.verify_manifest:
            result = verify_real_daw_showcase_manifest(args.verify_manifest)
            _emit(result, as_json=args.json)
            return 0 if result.get("ok") else 1

        if args.assemble:
            if not args.audio or not args.receipts_dir:
                print("Error: --assemble/--mux requires --audio and --receipts-dir.", file=sys.stderr)
                return 2
            result = assemble_real_daw_showcase(
                audio_path=args.audio,
                receipts_dir=args.receipts_dir,
                output_dir=args.output_dir,
                video_path=args.video,
                frames_dir=args.frames_dir,
                fps=args.fps,
                daw=args.daw,
                wm_class=args.wm_class,
                run_jev_vision=args.run_jev_vision,
                live=args.live,
            )
            _emit(result, as_json=args.json)
            return int(result.get("exit_code", 0 if result.get("ok") else 1))

        if args.run_live_seat:
            result = run_real_daw_docker_seat(
                output_dir=args.output_dir,
                daw=args.daw,
                image=args.image,
                duration_s=args.duration_s,
                display=args.display,
                live=True,
            )
            _emit(result, as_json=args.json)
            return int(result.get("exit_code", 0 if result.get("ok") else 1))

        # Default or --plan
        plan = build_real_daw_action_plan(
            daw=args.daw,
            duration_s=args.duration_s,
            display=args.display,
            wm_class=args.wm_class,
        )
        _emit(plan, as_json=args.json)
        return 0
    except InputPurityViolationError as exc:
        print(f"Purity violation: {exc}", file=sys.stderr)
        return INPUT_PURITY_EXIT_CODE
    except PrivatePathViolationError as exc:
        print(f"Privacy rail violation: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


def _dispatch_gh_real_daw_showcase(forwarded: list[str]) -> int:
    return main(forwarded)


COMMAND_SPEC = CommandSpec(
    name="gh-real-daw-showcase",
    help="Canon Law 1 real DAW (LMMS/REAPER) showcase driver & verifier.",
    dispatch=_dispatch_gh_real_daw_showcase,
    group="ghost_hands",
    passthrough=True,
)
