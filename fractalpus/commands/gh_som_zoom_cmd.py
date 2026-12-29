"""Drop-in CLI command cell: ``fractalpus gh-som-zoom``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.som_zoom_grounder import SomZoomGrounder, build_som_overlay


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
        "gh-som-zoom",
        help="Run Set-of-Mark (SoM) overlay tagging & iterative coarse-to-fine crop zoom grounding.",
    )
    parser.add_argument("--image", required=True, help="Path to input PNG screenshot.")
    parser.add_argument("--query", default="", help="Target description or semantic query.")
    parser.add_argument("--out-overlay", default=None, help="Optional path to save SoM overlay PNG.")
    parser.add_argument(
        "--redact",
        action="append",
        type=_parse_rect_arg,
        default=[],
        metavar="X,Y,W,H",
        help="Sensitive region rectangle to redact #000000 before overlay/send (repeatable).",
    )
    parser.add_argument(
        "--zoom-depth",
        type=int,
        default=2,
        help="Number of iterative coarse-to-fine zoom refinement passes (default: 2).",
    )
    parser.add_argument(
        "--zoom-factor",
        type=float,
        default=2.5,
        help="Zoom factor per refinement pass (default: 2.5).",
    )
    parser.add_argument(
        "--min-box-px",
        type=int,
        default=6,
        help="Minimum candidate bounding-box side length in pixels (default: 6).",
    )
    parser.add_argument(
        "--edge-threshold",
        type=int,
        default=28,
        help="Luminance edge detection threshold (default: 28).",
    )
    parser.add_argument(
        "--alphanumeric",
        action="store_true",
        help="Assign alphanumeric SoM mark IDs (1..9, A..Z, ...).",
    )
    parser.add_argument(
        "--overlay-only",
        action="store_true",
        help="Only run Stage-1 SoM overlay tagging without Stage-2 zoom grounding.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.set_defaults(func=cmd_gh_som_zoom)
    return parser


def cmd_gh_som_zoom(args: argparse.Namespace) -> int:
    img_path = Path(args.image).expanduser()
    if not img_path.is_file():
        err = {"ok": False, "error": f"Image file not found: {img_path}"}
        if args.json:
            print(json.dumps(err, indent=2))
        else:
            print(f"error: {err['error']}", file=sys.stderr)
        return 1

    sensitive = list(args.redact or ())
    if args.out_overlay or args.overlay_only:
        overlay = build_som_overlay(
            img_path,
            sensitive_regions=sensitive,
            min_box_px=args.min_box_px,
            edge_threshold=args.edge_threshold,
            alphanumeric=args.alphanumeric,
        )
        if args.out_overlay:
            out_path = Path(args.out_overlay).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(overlay.overlay_png)
        if args.overlay_only:
            payload = {
                "ok": True,
                "mode": "overlay_only",
                "width": overlay.width,
                "height": overlay.height,
                "redaction_applied": overlay.redaction_applied,
                "redacted_regions_count": overlay.redacted_regions_count,
                "candidate_count": len(overlay.candidates),
                "candidates": [c.to_dict() for c in overlay.candidates],
                "out_overlay": str(args.out_overlay) if args.out_overlay else None,
            }
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                print(
                    f"SoM overlay: {overlay.width}x{overlay.height}, "
                    f"marks={len(overlay.candidates)}, "
                    f"redacted={overlay.redacted_regions_count}"
                )
            return 0

    grounder = SomZoomGrounder(
        zoom_factor=args.zoom_factor,
        max_zoom_depth=args.zoom_depth,
        min_box_px=args.min_box_px,
        edge_threshold=args.edge_threshold,
        alphanumeric=args.alphanumeric,
    )
    result = grounder.ground(
        img_path,
        query=args.query,
        sensitive_regions=sensitive,
    )
    payload = result.to_dict()
    payload["ok"] = result.hit
    if args.out_overlay:
        payload["out_overlay"] = str(args.out_overlay)

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"hit={result.hit} mark={result.mark_id} click={result.click_xy} "
            f"roi_norm_milli={result.roi_norm_milli} zoom_depth={result.zoom_depth} "
            f"kind={result.execution_kind} cost_usd={result.estimated_cost_usd}"
        )
    return 0 if result.hit else 2


COMMAND_SPEC = CommandSpec(
    name="gh-som-zoom",
    help="Set-of-Mark (SoM) overlay tagging and iterative coarse-to-fine crop zoom grounder.",
    register_parser=register_parser,
    handler=cmd_gh_som_zoom,
    group="ghost-hands",
)
