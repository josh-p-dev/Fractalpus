"""Ghost Hands ``prove-live`` CLI subcommand.

Runs end-to-end live verification proofs for Ghost Hands native desktop and
browser actuation lanes and emits a machine-readable JSON receipt or concise
plain-text summary.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any


def _first_present(mapping: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _format_native_summary(receipt: dict[str, Any]) -> tuple[str, str]:
    native = receipt.get("native_proof")
    if not isinstance(native, dict):
        native = receipt.get("native") if isinstance(receipt.get("native"), dict) else {}
    sha256 = _first_present(
        native,
        "artifact_sha256",
        "sha256",
        "after_sha256",
        "screenshot_sha256",
        default=_first_present(receipt, "native_artifact_sha256", default="n/a"),
    )
    pixel_diff = _first_present(
        native,
        "pixel_diff",
        "pixel_diff_ratio",
        "diff_pixels",
        "changed_pixels",
        default=_first_present(receipt, "native_pixel_diff", default="n/a"),
    )
    return str(sha256), str(pixel_diff)


def _format_browser_summary(receipt: dict[str, Any]) -> tuple[str, str]:
    browser = receipt.get("browser_proof")
    if not isinstance(browser, dict):
        browser = receipt.get("browser") if isinstance(receipt.get("browser"), dict) else {}
    dom_delta = _first_present(
        browser,
        "dom_delta",
        "dom_changed",
        "dom_diff",
        default=_first_present(receipt, "browser_dom_delta", default="n/a"),
    )
    console_errors = _first_present(
        browser,
        "console_error_count",
        "console_errors",
        default=_first_present(receipt, "browser_console_error_count", default="n/a"),
    )
    if isinstance(console_errors, list):
        console_errors = len(console_errors)
    return str(dom_delta), str(console_errors)


def format_prove_live_human(receipt: dict[str, Any]) -> str:
    """Format a Ghost Hands ``prove-live`` receipt for human-readable output."""
    status = receipt.get("verification_status", "UNKNOWN")
    focus_stolen = receipt.get("focus_stolen", "n/a")
    cursor_stolen = receipt.get("cursor_stolen", "n/a")
    native_sha256, native_pixel_diff = _format_native_summary(receipt)
    browser_dom_delta, browser_console_errors = _format_browser_summary(receipt)
    captures_dir = receipt.get("captures_dir", "n/a")
    outcomes_log = receipt.get("outcomes_log", "n/a")
    duration_ms = receipt.get("duration_ms", "n/a")

    lines = [
        f"verification_status: {status}",
        f"focus_stolen: {focus_stolen}",
        f"cursor_stolen: {cursor_stolen}",
        f"native_artifact_sha256: {native_sha256}",
        f"native_pixel_diff: {native_pixel_diff}",
        f"browser_dom_delta: {browser_dom_delta}",
        f"browser_console_error_count: {browser_console_errors}",
        f"captures_dir: {captures_dir}",
        f"outcomes_log: {outcomes_log}",
        f"duration_ms: {duration_ms}",
    ]
    error = receipt.get("error")
    if error:
        lines.append(f"error: {error}")
    return "\n".join(lines)


def cmd_hands_prove_live(args: argparse.Namespace) -> int:
    """Execute Ghost Hands live verification proofs and report the receipt."""
    as_json = bool(getattr(args, "json", False))
    try:
        from fractalpus.ghost_hands.prove_live import run_prove_live

        receipt = run_prove_live(
            output_dir=getattr(args, "output_dir", None),
            timeout_sec=getattr(args, "timeout", 60.0),
            repo_root=getattr(args, "repo", "."),
        )
    except Exception as exc:  # noqa: BLE001 — fail-closed CLI boundary emits structured FAILED receipt
        failed_receipt: dict[str, Any] = {
            "verification_status": "FAILED",
            "ok": False,
            "error_type": exc.__class__.__name__,
            "error": str(exc),
        }
        if as_json:
            print(json.dumps(failed_receipt, indent=2))
        else:
            sys.stderr.write(
                f"error (ghost-hands prove-live): {exc.__class__.__name__}: {exc}\n"
            )
        return 1

    if as_json:
        print(json.dumps(receipt, indent=2))
    else:
        print(format_prove_live_human(receipt))

    return 0 if receipt.get("verification_status") == "LIVE_VERIFIED" else 1


def register_prove_live_subparser(
    hands_sub: argparse._SubParsersAction[Any],
) -> argparse.ArgumentParser:
    """Register the ``prove-live`` subcommand on a Ghost Hands subparser."""
    parser = hands_sub.add_parser(
        "prove-live",
        help="Run live Ghost Hands verification proofs and emit a receipt.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON receipt.",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help=(
            "Optional directory under .ops/ for captures "
            "(defaults to .ops/captures/prove_live)."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="Per-proof timeout in seconds (default: 60.0).",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Repository root path (default: '.').",
    )
    parser.set_defaults(func=cmd_hands_prove_live)
    return parser
