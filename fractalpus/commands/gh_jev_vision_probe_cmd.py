"""Cellular CLI command: ``fractalpus gh-jev-vision-probe`` (hosted Jev vision probe)."""

from __future__ import annotations

import argparse
import json
import struct
import sys
import zlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.jev_verifier import (
    JevVisualEffectVerifier,
    extract_live_image_assets,
    validate_live_image_payload,
)

_COMMAND_HELP = "Probe or validate the hosted jev-1.16.0 vision payload and receipt path."
_DEFAULT_EXPECTED_EFFECT = "The green confirmation badge appeared in the after frame."
_SYNTHETIC_WIDTH = 320
_SYNTHETIC_HEIGHT = 320


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _render_synthetic_png(
    width: int = _SYNTHETIC_WIDTH,
    height: int = _SYNTHETIC_HEIGHT,
    *,
    background_rgb: tuple[int, int, int] = (32, 40, 52),
    badge_rgb: tuple[int, int, int] | None = None,
) -> bytes:
    """Build a valid RGB PNG in memory using only Python stdlib."""
    bg = bytes(background_rgb)
    row_bg = b"\x00" + (bg * width)
    if badge_rgb is None:
        raw_scanlines = row_bg * height
    else:
        badge = bytes(badge_rgb)
        x0 = width // 4
        x1 = (width * 3) // 4
        y0 = height // 4
        y1 = (height * 3) // 4
        row_badge = b"\x00" + (bg * x0) + (badge * (x1 - x0)) + (bg * (width - x1))
        rows = [row_badge if y0 <= y < y1 else row_bg for y in range(height)]
        raw_scanlines = b"".join(rows)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(raw_scanlines, level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _build_synthetic_pair() -> tuple[bytes, bytes]:
    before = _render_synthetic_png(background_rgb=(32, 40, 52), badge_rgb=None)
    after = _render_synthetic_png(background_rgb=(32, 40, 52), badge_rgb=(46, 196, 112))
    return before, after


def _build_parser(prog: str = "fractalpus gh-jev-vision-probe") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=_COMMAND_HELP,
    )
    parser.add_argument(
        "--image",
        default=None,
        help="Optional path to a single image frame.",
    )
    parser.add_argument(
        "--before",
        default=None,
        help="Optional path to a before-action image frame.",
    )
    parser.add_argument(
        "--after",
        default=None,
        help="Optional path to an after-action image frame.",
    )
    parser.add_argument(
        "--synthetic",
        action="store_true",
        help="Generate a valid synthetic 320x320 PNG before/after pair in memory.",
    )
    parser.add_argument(
        "--expected-effect",
        default=_DEFAULT_EXPECTED_EFFECT,
        help=f"Expected visual effect prompt (default: {_DEFAULT_EXPECTED_EFFECT!r}).",
    )
    parser.add_argument(
        "--validate-only",
        "--dry-run",
        dest="validate_only",
        action="store_true",
        help="Build and validate the jev-1.16.0 image payload schema without calling the hosted API.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit clean JSON output (never includes base64 image data or API keys).",
    )
    return parser


def _print_error(message: str, *, error_type: str, as_json: bool) -> None:
    if as_json:
        print(
            json.dumps(
                {"ok": False, "error_type": error_type, "error": message},
                indent=2,
            ),
            file=sys.stderr,
        )
    else:
        print(f"Error ({error_type}): {message}", file=sys.stderr)


def _print_result(result: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2, default=str))
        return

    ok = bool(result.get("ok", False))
    print(f"Mode               : {result.get('mode', 'unknown')}")
    print(f"Input mode         : {result.get('input_mode', 'unknown')}")
    print(f"Result             : {'PASS' if ok else 'FAIL'}")
    print(f"Verification level : {result.get('verification_level', 'unknown')}")
    print(f"Hosted API called  : {bool(result.get('hosted_api_called', False))}")

    validation = result.get("validation")
    if isinstance(validation, Mapping):
        print(f"Asset count        : {validation.get('asset_count', 0)}")
        print(f"Asset keys         : {validation.get('asset_keys', [])}")
        print(f"Enable images      : {validation.get('enable_images', False)}")
        if validation.get("errors"):
            print(f"Validation errors  : {validation.get('errors')}")

    receipt = result.get("receipt")
    if isinstance(receipt, Mapping):
        print(f"Receipt status     : {receipt.get('status')}")
        print(f"Receipt state      : {receipt.get('state')}")
        print(f"Hosted available   : {receipt.get('hosted_jev_available')}")
        print(f"Model ID           : {receipt.get('model_id')}")
        print(f"Call IDs           : {receipt.get('call_ids', [])}")
        if receipt.get("error"):
            print(f"Error              : {receipt.get('error')}")


def _load_image_file(raw_path: str, label: str) -> bytes:
    path = Path(raw_path)
    if not path.is_file():
        raise FileNotFoundError(f"{label} image path does not exist: {raw_path}")
    return path.read_bytes()


def _load_probe_state(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    has_image = bool(args.image)
    has_before = bool(args.before)
    has_after = bool(args.after)

    if has_before or has_after:
        state: dict[str, Any] = {}
        if has_before:
            state["before_image"] = _load_image_file(args.before, "--before")
        if has_after:
            state["after_image"] = _load_image_file(args.after, "--after")
        input_mode = "pair" if (has_before and has_after) else "single_frame"
        return state, input_mode

    if has_image:
        return {"image": _load_image_file(args.image, "--image")}, "single"

    # Default to synthetic when neither --synthetic, --image, nor --before/--after is provided.
    before_bytes, after_bytes = _build_synthetic_pair()
    return {"before_image": before_bytes, "after_image": after_bytes}, "synthetic_pair"


def _normalize_validation(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        data = dict(raw)
    else:
        data = {
            "valid": bool(getattr(raw, "valid", getattr(raw, "ok", False))),
            "ok": bool(getattr(raw, "ok", getattr(raw, "valid", False))),
            "asset_count": int(getattr(raw, "asset_count", 0)),
            "asset_keys": list(getattr(raw, "asset_keys", ())),
            "enable_images": bool(getattr(raw, "enable_images", False)),
            "dimensions": getattr(raw, "dimensions", None),
            "errors": list(getattr(raw, "errors", ())),
        }
    errors = list(data.get("errors", ()))
    is_valid = bool(data.get("valid", data.get("ok", not bool(errors))))
    return {
        "valid": is_valid,
        "ok": is_valid,
        "asset_count": int(data.get("asset_count", 0)),
        "asset_keys": list(data.get("asset_keys", ())),
        "enable_images": bool(data.get("enable_images", True)),
        "dimensions": data.get("dimensions"),
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    as_json = bool(args.json)
    try:
        state, input_mode = _load_probe_state(args)
    except FileNotFoundError as exc:
        _print_error(str(exc), error_type="FileNotFoundError", as_json=as_json)
        return 2

    if args.validate_only:
        wire_state, assets = extract_live_image_assets(state)
        raw_validation = validate_live_image_payload(wire_state, assets, enable_images=True)
        validation = _normalize_validation(raw_validation)
        is_valid = bool(validation["ok"]) and not validation["errors"]
        result: dict[str, Any] = {
            "ok": is_valid,
            "mode": "validate_only",
            "verification_level": "unit_verified",
            "hosted_api_called": False,
            "expected_effect": args.expected_effect,
            "input_mode": input_mode,
            "validation": validation,
        }
        _print_result(result, as_json=as_json)
        return 0 if is_valid else 1

    receipt = JevVisualEffectVerifier().verify_effect(state, args.expected_effect)
    if receipt.status == "ok" and receipt.hosted_jev_available is True and bool(receipt.call_ids):
        verification_level = "live_verified"
    elif not receipt.hosted_jev_available:
        verification_level = "unavailable"
    else:
        verification_level = "error"

    ok = bool(receipt.status == "ok" and receipt.hosted_jev_available)
    result = {
        "ok": ok,
        "mode": "live",
        "verification_level": verification_level,
        "hosted_api_called": bool(receipt.hosted_jev_available and receipt.call_ids),
        "expected_effect": args.expected_effect,
        "input_mode": input_mode,
        "receipt": receipt.to_dict(),
    }
    _print_result(result, as_json=as_json)
    return 0 if ok else 1


def _dispatch_gh_jev_vision_probe(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_gh_jev_vision_probe(args: argparse.Namespace) -> int:
    return _dispatch_gh_jev_vision_probe(
        list(getattr(args, "gh_jev_vision_probe_args", []) or [])
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-jev-vision-probe",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p.add_argument("gh_jev_vision_probe_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_gh_jev_vision_probe)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-jev-vision-probe",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_gh_jev_vision_probe,
    passthrough=True,
    dispatch=_dispatch_gh_jev_vision_probe,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
