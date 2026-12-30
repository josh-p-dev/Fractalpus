"""Cellular CLI command: ``fractalpus gh-daw-gui``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.daw_gui_hardware_crucible import (
    DEFAULT_CAPTURE_DIR,
    DEFAULT_RECEIPT_PATH,
    INPUT_PURITY_EXIT_CODE,
    SUPPORTED_DAWS,
    InputPurityViolationError,
    PrivatePathViolationError,
    probe_daw_gui_host,
    run_daw_gui_crucible,
    verify_wav_audio,
)


def _build_parser(prog: str = "fractalpus gh-daw-gui") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Canon Law 1 hardware-input DAW / audio GUI container crucible.",
    )
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="Probe host RAM/CPU/GPU headroom, dynamic seat capacity, and installed DAWs.",
    )
    parser.add_argument(
        "--verify-wav",
        default=None,
        help="Verify a WAV audio file for non-silent AC RMS and spectral energy.",
    )
    parser.add_argument(
        "--daw",
        default="reaper",
        choices=list(SUPPORTED_DAWS),
        help="Target DAW application (default: reaper).",
    )
    parser.add_argument(
        "--display",
        type=int,
        default=2,
        help="Isolated X11 display index (must be >= 2, default: 2).",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_RECEIPT_PATH),
        help=f"Output receipt JSON path (default: {DEFAULT_RECEIPT_PATH}).",
    )
    parser.add_argument(
        "--capture-dir",
        default=str(DEFAULT_CAPTURE_DIR),
        help=f"Capture directory path (default: {DEFAULT_CAPTURE_DIR}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 2
        return code

    if args.display < 2:
        print(
            f"Error: --display must be >= 2 to preserve Desktop-1 isolation (got {args.display}).",
            file=sys.stderr,
        )
        return 2

    if args.verify_wav is not None:
        result = verify_wav_audio(args.verify_wav)
        if args.json:
            print(json.dumps(result.to_dict(), indent=2))
        else:
            print(f"WAV valid            : {result.valid}")
            print(f"Reason               : {result.reason}")
            print(f"Duration (s)         : {result.duration_seconds:.4f}")
            print(f"RMS (dBFS)           : {result.rms_dbfs:.2f}")
            print(f"Spectral ratio       : {result.spectral_energy_ratio:.4f}")
            print(f"Dominant freq (Hz)   : {result.dominant_freq_hz:.1f}")
        return 0 if result.valid else 1

    if args.probe_only:
        try:
            probe = probe_daw_gui_host(daw=args.daw, display=args.display)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(probe, indent=2, default=str))
        else:
            cap = probe.get("dynamic_seat_capacity") or {}
            print(f"DAW                  : {probe.get('daw')}")
            print(f"Display              : {probe.get('display')}")
            print(f"Selected binary      : {probe.get('selected_daw_binary')}")
            print(f"Recommended seats    : {cap.get('recommended_seats', 0)}")
            print(f"Limiting factor      : {cap.get('limiting_factor')}")
        return 0

    try:
        receipt = run_daw_gui_crucible(
            daw=args.daw,
            display=int(args.display),
            output_path=args.output,
            capture_dir=args.capture_dir,
        )
    except InputPurityViolationError as exc:
        print(f"Input purity violation: {exc}", file=sys.stderr)
        return INPUT_PURITY_EXIT_CODE
    except PrivatePathViolationError as exc:
        print(f"Privacy rail violation: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    passed = bool(receipt.get("passed", False))
    if args.json:
        print(json.dumps(receipt, indent=2, default=str))
    else:
        print(f"DAW                  : {receipt.get('daw')}")
        print(f"Display              : {receipt.get('display')}")
        print(f"Purity chain valid   : {receipt.get('purity_chain_verified')}")
        print(f"Passed               : {passed}")
        if receipt.get("failure_reason"):
            print(f"Failure reason       : {receipt.get('failure_reason')}")
    return 0 if passed else 1


def _dispatch_gh_daw_gui(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_daw_gui(args: argparse.Namespace) -> int:
    return _dispatch_gh_daw_gui(list(getattr(args, "gh_daw_gui_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-daw-gui",
        add_help=False,
        help="Canon Law 1 hardware-input DAW / audio GUI container crucible.",
    )
    p.add_argument("gh_daw_gui_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_daw_gui)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-daw-gui",
    help="Canon Law 1 hardware-input DAW / audio GUI container crucible.",
    register_parser=register_parser,
    handler=cmd_gh_daw_gui,
    passthrough=True,
    dispatch=_dispatch_gh_daw_gui,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
