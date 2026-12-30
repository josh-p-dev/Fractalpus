"""Public run_ab_diff API and CLI parser/entrypoint for A/B diff."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.visual_cells.ab_assertions import (
    load_blind_assertions,
    load_journey,
)
from fractalpus.ghost_hands.visual_cells.ab_compare import compare_tab_snapshots
from fractalpus.ghost_hands.visual_cells.ab_constants import (
    ABDiffReceipt,
    RunnerCallback,
)
from fractalpus.ghost_hands.visual_cells.ab_journey import _run_live_two_tab
from fractalpus.ghost_hands.visual_cells.effects import _emit_ab_diff_decision_effect


async def run_ab_diff(
    baseline_url: str,
    candidate_url: str,
    *,
    assertions_path: Path | None = None,
    journey_path: Path | None = None,
    headless: bool = True,
    timeout: float = 15.0,
    runner: RunnerCallback | None = None,
    screenshots_dir: Path | str | None = None,
    screenshot_format: str = "jpeg",
    jpeg_quality: int = 80,
) -> ABDiffReceipt:
    """Run a parallel 2-tab CDP A/B diff and return a structured receipt."""
    try:
        validated_dir: Path | None = None
        if screenshots_dir is not None:
            from fractalpus.ghost_hands.visual_qa_runner import (
                enforce_capture_ring_buffer,
                validate_private_capture_path,
                write_capture_metadata,
            )

            validated_dir = validate_private_capture_path(screenshots_dir)

        assertions = load_blind_assertions(Path(assertions_path)) if assertions_path else None
        journey = load_journey(Path(journey_path) if journey_path else None)

        if runner is not None:
            result = runner(
                baseline_url,
                candidate_url,
                journey,
                headless=headless,
                timeout=timeout,
            )
            if asyncio.iscoroutine(result):
                baseline_snap, candidate_snap = await result
            else:
                baseline_snap, candidate_snap = result
        else:
            baseline_snap, candidate_snap = await _run_live_two_tab(
                baseline_url,
                candidate_url,
                journey,
                headless=headless,
                timeout=timeout,
                screenshot_format=screenshot_format,
                jpeg_quality=jpeg_quality,
            )

        if validated_dir is not None:
            validated_dir.mkdir(parents=True, exist_ok=True)
            fmt_is_jpeg = screenshot_format.lower() in {"jpeg", "jpg"}
            for name, snap in (("baseline", baseline_snap), ("candidate", candidate_snap)):
                raw = snap.screenshot_png_bytes
                if not raw:
                    continue
                if raw.startswith(b"\xff\xd8\xff"):
                    ext, codec, qual = "jpg", "jpeg", int(jpeg_quality)
                elif raw.startswith(b"\x89PNG"):
                    ext, codec, qual = "png", "png", None
                elif fmt_is_jpeg:
                    ext, codec, qual = "jpg", "jpeg", int(jpeg_quality)
                else:
                    ext, codec, qual = "png", "png", None
                out_path = validated_dir / f"{name}.{ext}"
                out_path.write_bytes(raw)
                write_capture_metadata(
                    out_path,
                    capture_root=validated_dir,
                    codec=codec,
                    quality=qual,
                )
            enforce_capture_ring_buffer(validated_dir)

        receipt = compare_tab_snapshots(baseline_snap, candidate_snap, assertions=assertions)
    except Exception:
        _emit_ab_diff_decision_effect(
            action="run_ab_diff",
            consumer_id="ghost_hands.ab_diff.receipt_consumer",
            activation_mechanism="fractalpus/ghost_hands/ab_diff_runner.py:run_ab_diff",
            before="pending_ab_diff",
            after="run_error",
            receipt_id=hashlib.sha256(
                f"{baseline_url}|{candidate_url}|error".encode()
            ).hexdigest()[:12],
            effective=False,
            crashed=True,
        )
        raise

    digest = hashlib.sha256(
        f"{baseline_url}|{candidate_url}|{receipt.verdict}|{len(receipt.regressions)}".encode()
    ).hexdigest()[:12]
    _emit_ab_diff_decision_effect(
        action="run_ab_diff",
        consumer_id="ghost_hands.ab_diff.receipt_consumer",
        activation_mechanism="fractalpus/ghost_hands/ab_diff_runner.py:run_ab_diff",
        before="pending_ab_diff",
        after=f"receipt:{receipt.verdict}",
        receipt_id=f"ab_diff:{digest}",
        effective=True,
        detail={
            "verdict": receipt.verdict,
            "regressions": len(receipt.regressions),
            "assertions_applied": receipt.assertions_applied,
            "focus_stolen": receipt.focus_stolen,
            "headless": bool(headless),
        },
    )
    return receipt


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus ghost_hands ab-diff",
        description="Run a parallel 2-tab CDP A/B visual & behavioral diff.",
    )
    parser.add_argument("--baseline-url", required=True, help="Baseline URL for tab A.")
    parser.add_argument("--candidate-url", required=True, help="Candidate URL for tab B.")
    parser.add_argument(
        "--assertions-path",
        "--rubric-path",
        dest="assertions_path",
        default=None,
        help="Optional blind CoS assertions JSON path (alias: --rubric-path).",
    )
    parser.add_argument(
        "--journey-path",
        dest="journey_path",
        default=None,
        help="Optional semantic journey JSON path.",
    )
    parser.add_argument(
        "--output",
        dest="output",
        default=None,
        help="Optional path to write the JSON receipt.",
    )
    parser.add_argument(
        "--screenshots-dir",
        dest="screenshots_dir",
        default=None,
        help="Optional private directory to persist baseline/candidate captures with metadata.",
    )
    parser.add_argument(
        "--headless",
        dest="headless",
        action="store_true",
        default=True,
        help="Run Chromium headless (default: True).",
    )
    parser.add_argument(
        "--no-headless",
        dest="headless",
        action="store_false",
        help="Run Chromium off-screen instead of headless.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="Per-tab command/navigation timeout in seconds (default: 15.0).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit receipt JSON to stdout.",
    )
    return parser


def _classify_cli_error(exc: BaseException) -> str:
    if isinstance(exc, FileNotFoundError):
        return "file_not_found"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    if isinstance(exc, IsADirectoryError):
        return "is_a_directory"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, OSError):
        return "os_error"
    if isinstance(exc, (json.JSONDecodeError, ValueError)):
        return "invalid_input"
    return "runtime_error"


def ab_diff_main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        receipt = asyncio.run(
            run_ab_diff(
                str(args.baseline_url),
                str(args.candidate_url),
                assertions_path=Path(args.assertions_path) if args.assertions_path else None,
                journey_path=Path(args.journey_path) if args.journey_path else None,
                headless=bool(args.headless),
                timeout=float(args.timeout),
                screenshots_dir=Path(args.screenshots_dir) if args.screenshots_dir else None,
            )
        )
        payload = receipt.to_dict()
        if args.output:
            out_path = Path(args.output)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:
        _emit_ab_diff_decision_effect(
            action="main",
            consumer_id="ghost_hands.ab_diff.cli_output_consumer",
            activation_mechanism="fractalpus/ghost_hands/ab_diff_runner.py:main",
            before="cli_invoked",
            after="cli_error",
            receipt_id=hashlib.sha256(
                f"{args.baseline_url}|{args.candidate_url}|cli_error".encode()
            ).hexdigest()[:12],
            effective=False,
            crashed=True,
        )
        err_payload: dict[str, Any] = {
            "ok": False,
            "verdict": "FAIL",
            "error": _classify_cli_error(exc),
            "detail": str(exc),
        }
        filename = getattr(exc, "filename", None)
        if filename is not None:
            err_payload["path"] = str(filename)
        if args.json:
            print(json.dumps(err_payload))
        else:
            print(json.dumps(err_payload), file=sys.stderr)
        return 1

    _emit_ab_diff_decision_effect(
        action="main",
        consumer_id="ghost_hands.ab_diff.cli_output_consumer",
        activation_mechanism="fractalpus/ghost_hands/ab_diff_runner.py:main",
        before="cli_invoked",
        after=f"cli_verdict:{receipt.verdict}",
        receipt_id=hashlib.sha256(
            f"{args.baseline_url}|{args.candidate_url}|{receipt.verdict}".encode()
        ).hexdigest()[:12],
        effective=True,
        detail={
            "verdict": receipt.verdict,
            "regressions": len(receipt.regressions),
            "output_written": bool(args.output),
        },
    )
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"ab-diff verdict={receipt.verdict} "
            f"regressions={len(receipt.regressions)} "
            f"assertions={receipt.assertions_applied} "
            f"focus_stolen={receipt.focus_stolen}"
        )
    return 0 if receipt.verdict == "PASS" else 1
