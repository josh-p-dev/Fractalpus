"""Cellular CLI command: ``fractalpus gh-studio-mosaic``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.crucibles.studio_mosaic_inspector import (
    DEFAULT_CAPTURE_DIR,
    DEFAULT_MANIFEST_PATH,
    build_studio_mosaic_manifest,
    inspect_airlocked_artifacts,
    probe_studio_mosaic_host,
    validate_airlocked_capture_path,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError


def _build_parser(prog: str = "fractalpus gh-studio-mosaic") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Watchable live studio mosaic preview & privacy-airlocked artifact inspector."
        ),
    )
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="Probe host RAM/CPU headroom for multi-pane studio mosaic observation.",
    )
    parser.add_argument(
        "--inspect-artifacts",
        action="store_true",
        help="Audit and emit a SHA-256 privacy-verified receipt for artifacts in --capture-dir.",
    )
    parser.add_argument(
        "--seats",
        type=int,
        default=3,
        help="Number of concurrent studio seats to lay out in the mosaic (default: 3).",
    )
    parser.add_argument(
        "--base-display",
        type=int,
        default=2,
        help="Starting X11 display index (must be >= 2, default: 2).",
    )
    parser.add_argument(
        "--capture-dir",
        default=None,
        help=(
            "Airlocked capture directory inside .ops/captures/ "
            f"(default: {DEFAULT_CAPTURE_DIR})."
        ),
    )
    parser.add_argument(
        "--manifest",
        default=None,
        help=(
            "Path to an existing airlocked mosaic manifest JSON inside .ops/captures/ "
            "to load and verify."
        ),
    )
    parser.add_argument(
        "--output",
        default=None,
        help=(
            "Output JSON path inside .ops/captures/ "
            f"(default: {DEFAULT_MANIFEST_PATH})."
        ),
    )
    parser.add_argument(
        "--no-composite",
        action="store_true",
        help="Skip composite preview PNG rendering even when pane PNG captures exist.",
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
        return int(exc.code) if isinstance(exc.code, int) else 0

    if args.probe_only:
        try:
            result = probe_studio_mosaic_host(requested_seats=int(args.seats))
        except (ValueError, PrivatePathViolationError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(result, indent=2, default=str))
        else:
            print(f"Requested seats   : {result.get('requested_seats')}")
            print(f"Recommended seats : {result.get('recommended_seats')}")
            print(f"Within headroom   : {result.get('within_headroom')}")
            print(f"Airlock root      : {result.get('airlock_root')}")
        return 0

    if args.inspect_artifacts:
        try:
            receipt = inspect_airlocked_artifacts(
                capture_dir=args.capture_dir,
                output_path=args.output,
            )
        except (ValueError, PrivatePathViolationError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(receipt, indent=2, default=str))
        else:
            audit = receipt.get("airlock_audit", {})
            print(f"Capture dir    : {receipt.get('capture_dir')}")
            print(f"Verified files : {audit.get('verified_count', 0)}")
            print(f"Violations     : {audit.get('violation_count', 0)}")
            print(f"Result         : {'PASS' if receipt.get('passed') else 'FAIL'}")
        return 0 if receipt.get("passed") else 1

    if args.manifest is not None:
        try:
            manifest_path = validate_airlocked_capture_path(args.manifest)
            if not manifest_path.is_file():
                print(f"Error: manifest file not found: {manifest_path}", file=sys.stderr)
                return 2
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (ValueError, PrivatePathViolationError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(loaded, indent=2, default=str))
        else:
            grid = loaded.get("grid", {})
            print(f"Manifest path : {manifest_path}")
            print(f"Grid          : {grid.get('cols')}x{grid.get('rows')} ({grid.get('seat_count')} seats)")
        return 0

    try:
        manifest = build_studio_mosaic_manifest(
            seat_count=int(args.seats),
            base_display=int(args.base_display),
            capture_dir=args.capture_dir,
            output_path=args.output,
            render_composite=not bool(args.no_composite),
        )
    except (ValueError, PrivatePathViolationError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(manifest, indent=2, default=str))
    else:
        grid = manifest.get("grid", {})
        print(f"Run ID        : {manifest.get('run_id')}")
        print(f"Grid          : {grid.get('cols')}x{grid.get('rows')} ({grid.get('seat_count')} seats)")
        print(f"Manifest path : {manifest.get('manifest_path')}")
        if manifest.get("composite_png_path"):
            print(f"Composite PNG : {manifest.get('composite_png_path')}")
    return 0


def _dispatch_gh_studio_mosaic(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_studio_mosaic(args: argparse.Namespace) -> int:
    return _dispatch_gh_studio_mosaic(list(getattr(args, "gh_studio_mosaic_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-studio-mosaic",
        add_help=False,
        help="Watchable live studio mosaic preview & privacy-airlocked artifact inspector.",
    )
    p.add_argument("gh_studio_mosaic_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_studio_mosaic)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-studio-mosaic",
    help="Watchable live studio mosaic preview & privacy-airlocked artifact inspector.",
    register_parser=register_parser,
    handler=cmd_gh_studio_mosaic,
    passthrough=True,
    dispatch=_dispatch_gh_studio_mosaic,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
