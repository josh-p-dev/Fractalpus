"""Drop-in cellular CLI command: ``fractalpus gh-blender-choreography``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.blender_cycles_choreography import (
    ChoreographyShot,
    InputPurityViolationError,
    compute_os_headroom_concurrency,
    default_fight_choreography_shots,
    run_blender_cycles_choreography,
)

INPUT_PURITY_EXIT_CODE = 3


def _build_parser(prog: str = "fractalpus gh-blender-choreography") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Multi-shot Blender Cycles fight-choreography crucible driven strictly "
            "via OS hardware mouse/keyboard/hotkey primitives (Canon Law 1)."
        ),
    )
    parser.add_argument(
        "--shots",
        type=int,
        default=3,
        help="Number of choreography shots to run (default: 3).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Synthesize valid distinct PNG frames & Cycles outputs inside .ops/captures/ (live_verified=False).",
    )
    parser.add_argument(
        "--probe-headroom",
        action="store_true",
        help="Probe OS headroom-governed concurrency budget without executing shots.",
    )
    parser.add_argument(
        "--backend",
        default="win32_sendinput",
        help="OS hardware input backend (default: win32_sendinput).",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Optional path to write the JSON choreography receipt.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def _select_shots(count: int) -> tuple[ChoreographyShot, ...]:
    base = default_fight_choreography_shots()
    if count <= len(base):
        return base[:count]
    shots = list(base)
    for idx in range(len(base), count):
        template = base[idx % len(base)]
        shots.append(
            ChoreographyShot(
                shot_id=f"shot_{idx + 1:02d}_{template.camera_rig}",
                title=f"{template.title} (Take {idx + 1})",
                camera_rig=template.camera_rig,
                focal_length_mm=template.focal_length_mm,
                frame_start=idx * 48 + 1,
                frame_end=(idx + 1) * 48,
                keyframe_notes=template.keyframe_notes,
                lighting_preset=template.lighting_preset,
                render_samples=template.render_samples,
            )
        )
    return tuple(shots)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    if int(args.shots) <= 0:
        print(f"Error: --shots must be a positive integer, got {args.shots}", file=sys.stderr)
        return 1

    if args.probe_headroom:
        budget = compute_os_headroom_concurrency(int(args.shots))
        payload = budget.to_dict()
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"Requested shots       : {budget.requested}")
            print(f"Effective concurrency : {budget.effective_concurrency}")
            print(f"RAM available (MB)    : {budget.ram_available_mb}")
            print(f"Governor reason       : {budget.governor_reason}")
        return 0

    try:
        shots = _select_shots(int(args.shots))
        receipt = run_blender_cycles_choreography(
            shots=shots,
            input_backend=str(args.backend),
            dry_run=bool(args.dry_run),
        )
    except InputPurityViolationError as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "violation_code": exc.violation_code,
                        "error": str(exc),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(
                f"FAIL (exit {INPUT_PURITY_EXIT_CODE}) {exc.violation_code}: {exc}",
                file=sys.stderr,
            )
        return INPUT_PURITY_EXIT_CODE
    except (OSError, RuntimeError, ValueError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2, sort_keys=True))
        else:
            print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    payload = receipt.to_dict()
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"Run ID            : {receipt.run_id}")
        print(f"Dry run           : {receipt.dry_run}")
        print(f"Live verified     : {receipt.live_verified}")
        print(f"Input backend     : {receipt.input_backend}")
        print(f"Shots executed    : {len(receipt.shots)}")
        print(f"Purity chain OK   : {receipt.purity_chain_verified} ({receipt.purity_chain_reason})")
        print(f"Capture dir       : {receipt.capture_dir}")
        print(f"Result            : {'PASS' if receipt.ok else 'FAIL'}")

    return 0 if receipt.ok else 1


def _dispatch_gh_blender_choreography(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_blender_choreography(args: argparse.Namespace) -> int:
    return _dispatch_gh_blender_choreography(
        list(getattr(args, "gh_blender_choreography_args", []) or [])
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-blender-choreography",
        add_help=False,
        help="Multi-shot Blender Cycles fight-choreography crucible driven by OS hardware input.",
    )
    p.add_argument("gh_blender_choreography_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_blender_choreography)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-blender-choreography",
    help="Multi-shot Blender Cycles fight-choreography crucible driven by OS hardware input.",
    register_parser=register_parser,
    handler=cmd_gh_blender_choreography,
    passthrough=True,
    dispatch=_dispatch_gh_blender_choreography,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
