"""Drop-in CLI command cell: ``fractalpus gh-recovery``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
Provides CLI access to visual recovery pixel-delta assertions, modal interrupt
detection, de-opt recovery loop configuration, and Canon Law 1 input-purity
receipt verification.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.input_purity_gate import verify_input_purity
from fractalpus.ghost_hands.visual_recovery import (
    DeoptRecoveryLoop,
    ModalInterruptDetector,
    PixelAssertionGate,
    RecoveryPolicy,
)


def _parse_rect_arg(raw: str) -> tuple[int, int, int, int]:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError(
            f"Invalid rectangle '{raw}': expected 'x,y,w,h'"
        )
    try:
        x, y, w, h = (int(p) for p in parts)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Invalid rectangle '{raw}': coordinates must be integers"
        ) from exc
    if w <= 0 or h <= 0:
        raise argparse.ArgumentTypeError(
            f"Invalid rectangle '{raw}': width and height must be > 0"
        )
    return (x, y, w, h)


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-recovery",
        help=(
            "Run Ghost Hands visual recovery pixel-delta assertion, modal interrupt "
            "detection, or Canon Law 1 receipt verification."
        ),
    )
    parser.add_argument(
        "--pre-image",
        default=None,
        help="Path to pre-action PNG screenshot.",
    )
    parser.add_argument(
        "--post-image",
        default=None,
        help="Path to post-action PNG screenshot.",
    )
    parser.add_argument(
        "--roi",
        type=_parse_rect_arg,
        default=None,
        metavar="X,Y,W,H",
        help="Target control ROI rectangle 'X,Y,W,H' for localized pixel-delta assertion.",
    )
    parser.add_argument(
        "--redact",
        action="append",
        type=_parse_rect_arg,
        default=[],
        metavar="X,Y,W,H",
        help="Sensitive region rectangle to redact #000000 before analysis/send (repeatable).",
    )
    parser.add_argument(
        "--check-modal",
        action="store_true",
        help="Also run ModalInterruptDetector on the post-action screenshot.",
    )
    parser.add_argument(
        "--receipt",
        default=None,
        help="Path to a JSON execution/recovery receipt to verify via Canon Law 1 input purity gate.",
    )
    parser.add_argument(
        "--target-query",
        default="",
        help="Optional semantic target query or context hint for modal/recovery inspection.",
    )
    parser.add_argument(
        "--out-receipt",
        default=None,
        help="Optional output path to write the structured JSON verdict/receipt.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.set_defaults(func=cmd_gh_recovery)
    return parser


def _emit_output(payload: dict[str, Any], *, as_json: bool, out_receipt: str | None) -> None:
    if out_receipt:
        out_path = Path(out_receipt).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if as_json:
        print(json.dumps(payload, indent=2))


def cmd_gh_recovery(args: argparse.Namespace) -> int:
    if args.receipt:
        verdict = verify_input_purity(args.receipt)
        payload: dict[str, Any] = {
            "mode": "verify_receipt",
            "receipt": str(args.receipt),
            **verdict.to_dict(),
        }
        _emit_output(payload, as_json=bool(args.json), out_receipt=args.out_receipt)
        if not args.json:
            print(
                f"ok={verdict.ok} exit_code={verdict.exit_code} "
                f"hardware_events={verdict.hardware_event_count} "
                f"pixel_delta={verdict.pixel_delta:.6f} reason={verdict.reason}"
            )
        return verdict.exit_code

    if not args.pre_image or not args.post_image:
        err = {
            "ok": False,
            "error": "Provide either --receipt or both --pre-image and --post-image.",
        }
        _emit_output(err, as_json=bool(args.json), out_receipt=args.out_receipt)
        if not args.json:
            print(f"error: {err['error']}", file=sys.stderr)
        return 1

    pre_path = Path(args.pre_image).expanduser()
    post_path = Path(args.post_image).expanduser()
    for label, path in (("pre-image", pre_path), ("post-image", post_path)):
        if not path.is_file():
            err = {"ok": False, "error": f"{label} file not found: {path}"}
            _emit_output(err, as_json=bool(args.json), out_receipt=args.out_receipt)
            if not args.json:
                print(f"error: {err['error']}", file=sys.stderr)
            return 1

    sensitive = list(args.redact or ())
    pixel_gate = PixelAssertionGate()
    modal_detector = ModalInterruptDetector()
    policy = RecoveryPolicy()
    # Wire DeoptRecoveryLoop with the live gate/detector/policy components.
    recovery_loop = DeoptRecoveryLoop(
        pixel_gate=pixel_gate,
        modal_detector=modal_detector,
        policy=policy,
    )

    pixel_verdict = recovery_loop.pixel_gate.assert_delta(
        pre_path,
        post_path,
        target_roi=args.roi,
        sensitive_regions=sensitive,
    )

    modal_verdict = None
    if args.check_modal:
        modal_verdict = recovery_loop.modal_detector.detect(
            post_path,
            sensitive_regions=sensitive,
            pre_png=pre_path,
            context_hint=args.target_query or "",
        )

    payload = {
        "ok": pixel_verdict.ok,
        "mode": "visual_assertion",
        "pre_image": str(pre_path),
        "post_image": str(post_path),
        "target_query": args.target_query or "",
        "pixel_assertion": pixel_verdict.to_dict(),
        "modal_interrupt": modal_verdict.to_dict() if modal_verdict is not None else None,
        "recovery_needed": (not pixel_verdict.ok) or (
            modal_verdict is not None and modal_verdict.interrupted
        ),
        "recovery_policy": {
            "max_recovery_cycles": policy.max_recovery_cycles,
            "enable_modal_dismiss": policy.enable_modal_dismiss,
            "enable_reground": policy.enable_reground,
            "escape_key_fallback": policy.escape_key_fallback,
            "verify_input_purity": policy.verify_input_purity,
        },
    }
    _emit_output(payload, as_json=bool(args.json), out_receipt=args.out_receipt)
    if not args.json:
        modal_summary = (
            f" modal_interrupted={modal_verdict.interrupted} modal_kind={modal_verdict.modal_kind}"
            if modal_verdict is not None
            else ""
        )
        roi_delta_str = (
            f"{pixel_verdict.target_roi_changed_ratio:.6f}"
            if pixel_verdict.target_roi_changed_ratio is not None
            else "n/a"
        )
        print(
            f"ok={pixel_verdict.ok} anomaly={pixel_verdict.anomaly_state} "
            f"full_delta={pixel_verdict.full_frame_changed_ratio:.6f} "
            f"roi_delta={roi_delta_str}"
            f"{modal_summary}"
        )
    return 0 if pixel_verdict.ok else 2


COMMAND_SPEC = CommandSpec(
    name="gh-recovery",
    help="Ghost Hands visual recovery pixel-delta assertion, modal interrupt detector, and receipt verifier.",
    register_parser=register_parser,
    handler=cmd_gh_recovery,
    group="ghost-hands",
)
