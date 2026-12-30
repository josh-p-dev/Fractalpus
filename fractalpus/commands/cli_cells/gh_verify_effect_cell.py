"""Self-registering CLI cell for ``fractalpus ghost-hands verify-effect``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.visual_effect_verifier.diff_hash import compute_frame_delta
from fractalpus.ghost_hands.visual_effect_verifier.jev_verifier import (
    ALLOWED_CAPTURE_PROVENANCES,
    DEFAULT_CAPTURE_PROVENANCE,
    VisualEffectVerifier,
)
from fractalpus.ghost_hands.visual_effect_verifier.receipts import (
    VisualEffectReceipt,
    append_visual_effect_receipt,
)

PRIORITY = 100


def _parse_roi(raw: str | None) -> tuple[int, int, int, int] | None:
    """Parse and strictly validate ``x,y,w,h`` ROI strings."""
    if raw is None:
        return None
    parts = [p.strip() for p in str(raw).split(",")]
    if len(parts) != 4:
        raise ValueError(f"Invalid --roi {raw!r}: expected 4 comma-separated integers (x,y,w,h).")
    try:
        x, y, w, h = (int(p) for p in parts)
    except ValueError as exc:
        raise ValueError(
            f"Invalid --roi {raw!r}: all 4 values (x,y,w,h) must be integers."
        ) from exc
    if w <= 0 or h <= 0:
        raise ValueError(f"Invalid --roi {raw!r}: width and height must be positive (w > 0, h > 0).")
    return (x, y, w, h)


def _emit_error(exc: Exception, *, as_json: bool) -> int:
    err_payload = {
        "ok": False,
        "command": "gh-verify-effect",
        "error_type": type(exc).__name__,
        "error": str(exc),
    }
    if as_json:
        print(json.dumps(err_payload, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        sys.stderr.write(f"error (gh-verify-effect): {type(exc).__name__}: {exc}\n")
    return 1


def _emit_receipt(receipt: VisualEffectReceipt, *, as_json: bool) -> None:
    if as_json:
        print(receipt.to_json())
    else:
        status = "VERIFIED" if receipt.effect_verified else "NOT VERIFIED"
        print(
            f"{status} action={receipt.action} changed_ratio={receipt.changed_ratio:.6f} "
            f"confidence={receipt.confidence} hosted_api_called={receipt.hosted_api_called}"
        )
        print(f"reason={receipt.reason}")
        if receipt.error:
            print(f"error={receipt.error}")


def cmd_gh_verify_effect(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        before_path = Path(args.before)
        after_path = Path(args.after)
        if not before_path.is_file():
            raise FileNotFoundError(f"Before frame not found: {before_path}")
        if not after_path.is_file():
            raise FileNotFoundError(f"After frame not found: {after_path}")

        roi = _parse_roi(getattr(args, "roi", None))
        expected_effect = str(args.expect)
        retry_count = int(getattr(args, "retry_count", 0))
        max_retries = int(getattr(args, "max_retries", 2))
        zero_change_threshold = float(getattr(args, "min_changed_ratio", 0.0005))
        confidence_threshold = float(getattr(args, "confidence_threshold", 0.7))
        capture_provenance = str(getattr(args, "capture_provenance", DEFAULT_CAPTURE_PROVENANCE))
        receipt_ledger = getattr(args, "receipt_ledger", None)

        # Pre-check frame delta via diff_hash module for direct downstream wiring.
        _ = compute_frame_delta(before_path, after_path, roi=roi)

        verifier = VisualEffectVerifier(
            zero_change_threshold=zero_change_threshold,
            confidence_threshold=confidence_threshold,
            max_retries=max_retries,
            capture_provenance=capture_provenance,
        )
        receipt = verifier.verify(
            before_path,
            after_path,
            expected_effect,
            roi=roi,
            retry_count=retry_count,
            max_retries=max_retries,
            zero_change_threshold=zero_change_threshold,
            confidence_threshold=confidence_threshold,
            capture_provenance=capture_provenance,
            receipt_ledger_path=None,
        )
        if not isinstance(receipt, VisualEffectReceipt):
            raise TypeError(
                f"Expected VisualEffectReceipt, got {type(receipt).__name__}."
            )
        if receipt_ledger:
            append_visual_effect_receipt(receipt, receipt_ledger)

        _emit_receipt(receipt, as_json=as_json)
        return 0 if receipt.effect_verified else 1
    except Exception as exc:  # noqa: BLE001 - CLI boundary emits structured error JSON
        return _emit_error(exc, as_json=as_json)


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    """Register ``fractalpus ghost-hands verify-effect`` subparser."""
    skip = set(skip_cmds or ())
    if "gh-verify-effect" in skip:
        return

    p_ve = subparsers.add_parser(
        "gh-verify-effect",
        help="Verify whether a visual effect occurred between before and after frames.",
    )
    p_ve.add_argument("--before", required=True, help="Path to the before screenshot frame.")
    p_ve.add_argument("--after", required=True, help="Path to the after screenshot frame.")
    p_ve.add_argument("--expect", required=True, help="Expected visual effect description.")
    p_ve.add_argument(
        "--roi",
        default=None,
        help="Optional region of interest formatted as x,y,w,h (4 ints, w > 0, h > 0).",
    )
    p_ve.add_argument(
        "--retry-count",
        dest="retry_count",
        type=int,
        default=0,
        help="Current retry count (default: 0).",
    )
    p_ve.add_argument(
        "--max-retries",
        dest="max_retries",
        type=int,
        default=2,
        help="Maximum retries before escalating (default: 2).",
    )
    p_ve.add_argument(
        "--min-changed-ratio",
        dest="min_changed_ratio",
        type=float,
        default=0.0005,
        help="Minimum changed pixel ratio threshold (maps to zero_change_threshold; default: 0.0005).",
    )
    p_ve.add_argument(
        "--confidence-threshold",
        dest="confidence_threshold",
        type=float,
        default=0.7,
        help="Minimum verifier confidence threshold (default: 0.7).",
    )
    p_ve.add_argument(
        "--capture-provenance",
        dest="capture_provenance",
        default=DEFAULT_CAPTURE_PROVENANCE,
        choices=sorted(ALLOWED_CAPTURE_PROVENANCES),
        help=f"Capture provenance tag (default: {DEFAULT_CAPTURE_PROVENANCE}).",
    )
    p_ve.add_argument(
        "--receipt-ledger",
        dest="receipt_ledger",
        default=None,
        help="Optional JSONL ledger path to append the verification receipt.",
    )
    p_ve.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ve.set_defaults(func=cmd_gh_verify_effect)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_gh_verify_effect",
    "register_parser",
)
