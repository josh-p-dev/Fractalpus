"""CLI entrypoint for ``python -m fractalpus.multimodal_qa``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from fractalpus.multimodal_qa.runner import (
    run_audio_qa_gate,
    run_multimodal_qa_gate,
    run_smartscript_qa_gate,
    run_visual_qa_gate,
)
from fractalpus.multimodal_qa.types import scrub_local_path, validate_proof_bundle


def _status_exit_code(status: str) -> int:
    if status == "PASS":
        return 0
    if status == "ESCALATE":
        return 2
    return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.multimodal_qa",
        description="Run privacy-safe visual (PNG/HTML) and audio (WAV/MP3) QA gates.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    visual = sub.add_parser("visual", help="Evaluate a PNG or HTML visual asset.")
    visual.add_argument("path", help="Path to PNG or HTML asset.")
    visual.add_argument(
        "--provenance",
        default="synthetic_render",
        help="Capture provenance (repo_static_asset | synthetic_render | local_ephemeral_only).",
    )
    visual.add_argument(
        "--enable-jev",
        action="store_true",
        help="Enable hosted jev-1.16.0 multimodal review (blocked for local_ephemeral_only).",
    )
    visual.add_argument(
        "--jev-threshold",
        type=float,
        default=0.70,
        help="Minimum confidence threshold for hosted Jev decisions.",
    )
    visual.add_argument("--min-width", type=int, default=16, help="Minimum PNG width in pixels.")
    visual.add_argument("--min-height", type=int, default=16, help="Minimum PNG height in pixels.")
    visual.add_argument(
        "--min-contrast",
        type=float,
        default=None,
        help="Optional minimum WCAG contrast ratio override.",
    )
    visual.add_argument("--repo-root", default=None, help="Repository root for capability ledger emission.")
    visual.add_argument(
        "--ledger-provenance",
        default="live_execution",
        help="Ledger provenance (live_execution | dry_run | synthetic_test).",
    )
    visual.add_argument("--no-ledger", action="store_true", help="Disable capability ledger emission.")
    visual.add_argument("--json", action="store_true", help="Emit JSON output.")

    audio = sub.add_parser("audio", help="Evaluate a WAV or MP3 audio asset.")
    audio.add_argument("path", help="Path to WAV or MP3 asset.")
    audio.add_argument("--min-duration-s", type=float, default=0.2, help="Minimum duration in seconds.")
    audio.add_argument("--max-duration-s", type=float, default=None, help="Maximum duration in seconds.")
    audio.add_argument("--max-peak-dbfs", type=float, default=-0.1, help="Maximum allowed peak dBFS.")
    audio.add_argument(
        "--max-clipped-ratio",
        type=float,
        default=0.001,
        help="Maximum allowed ratio of clipped samples.",
    )
    audio.add_argument(
        "--silence-threshold-dbfs",
        type=float,
        default=-45.0,
        help="Silence detection threshold in dBFS.",
    )
    audio.add_argument(
        "--max-silence-gap-s",
        type=float,
        default=2.0,
        help="Maximum allowed silence gap in seconds.",
    )
    audio.add_argument("--min-lufs", type=float, default=-30.0, help="Minimum acceptable integrated LUFS.")
    audio.add_argument("--max-lufs", type=float, default=-8.0, help="Maximum acceptable integrated LUFS.")
    audio.add_argument("--no-ffmpeg", action="store_true", help="Skip ffprobe/ffmpeg backend.")
    audio.add_argument("--no-native", action="store_true", help="Skip native Blood duration verification.")
    audio.add_argument("--repo-root", default=None, help="Repository root for capability ledger emission.")
    audio.add_argument(
        "--ledger-provenance",
        default="live_execution",
        help="Ledger provenance (live_execution | dry_run | synthetic_test).",
    )
    audio.add_argument("--no-ledger", action="store_true", help="Disable capability ledger emission.")
    audio.add_argument("--json", action="store_true", help="Emit JSON output.")

    run = sub.add_parser("run", help="Run visual and/or audio QA gates together.")
    run.add_argument("--visual", default=None, help="Optional path to PNG or HTML visual asset.")
    run.add_argument("--audio", default=None, help="Optional path to WAV or MP3 audio asset.")
    run.add_argument(
        "--provenance",
        default="synthetic_render",
        help="Capture provenance (repo_static_asset | synthetic_render | local_ephemeral_only).",
    )
    run.add_argument(
        "--enable-jev",
        action="store_true",
        help="Enable hosted jev-1.16.0 multimodal review (blocked for local_ephemeral_only).",
    )
    run.add_argument(
        "--jev-threshold",
        type=float,
        default=0.70,
        help="Minimum confidence threshold for hosted Jev decisions.",
    )
    run.add_argument(
        "--smartscript",
        action="store_true",
        help="Return SmartScript envelope dictionary via run_smartscript_qa_gate.",
    )
    run.add_argument("--repo-root", default=None, help="Repository root for capability ledger emission.")
    run.add_argument(
        "--ledger-provenance",
        default="live_execution",
        help="Ledger provenance (live_execution | dry_run | synthetic_test).",
    )
    run.add_argument("--no-ledger", action="store_true", help="Disable capability ledger emission.")
    run.add_argument("--json", action="store_true", help="Emit JSON output.")

    validate_bundle = sub.add_parser(
        "validate-proof-bundle",
        help="Validate a Canon Law 1 visual/audio proof bundle JSON file.",
    )
    validate_bundle.add_argument("path", help="Path to proof bundle JSON file.")
    validate_bundle.add_argument("--json", action="store_true", help="Emit deterministic JSON output.")

    return parser


def _emit_error(message: str, *, as_json: bool) -> int:
    safe_msg = scrub_local_path(message)
    if as_json:
        print(
            json.dumps(
                {
                    "ok": False,
                    "status": "HOLD",
                    "decision": "hold",
                    "error": safe_msg,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(f"error: {safe_msg}", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 1

    as_json = bool(getattr(args, "json", False))
    emit_ledger = not bool(getattr(args, "no_ledger", False))

    try:
        if args.command == "visual":
            result = run_visual_qa_gate(
                args.path,
                provenance=args.provenance,
                enable_jev=bool(args.enable_jev),
                jev_confidence_threshold=args.jev_threshold,
                repo_root=args.repo_root,
                ledger_provenance=args.ledger_provenance,
                emit_ledger=emit_ledger,
                min_width=args.min_width,
                min_height=args.min_height,
                min_contrast_ratio=args.min_contrast,
            )
            payload = result.to_dict()
            status = result.status
            decision = result.decision
            summary = result.summary
        elif args.command == "audio":
            result = run_audio_qa_gate(
                args.path,
                repo_root=args.repo_root,
                ledger_provenance=args.ledger_provenance,
                emit_ledger=emit_ledger,
                min_duration_s=args.min_duration_s,
                max_duration_s=args.max_duration_s,
                max_peak_dbfs=args.max_peak_dbfs,
                max_clipped_ratio=args.max_clipped_ratio,
                silence_threshold_dbfs=args.silence_threshold_dbfs,
                max_silence_gap_s=args.max_silence_gap_s,
                min_lufs=args.min_lufs,
                max_lufs=args.max_lufs,
                prefer_ffmpeg=not bool(args.no_ffmpeg),
                prefer_native=not bool(args.no_native),
            )
            payload = result.to_dict()
            status = result.status
            decision = result.decision
            summary = result.summary
        elif args.command == "run":
            if args.smartscript:
                envelope = run_smartscript_qa_gate(
                    visual_path=args.visual,
                    audio_path=args.audio,
                    provenance=args.provenance,
                    enable_jev=bool(args.enable_jev),
                    jev_confidence_threshold=args.jev_threshold,
                    repo_root=args.repo_root,
                    ledger_provenance=args.ledger_provenance,
                    emit_ledger=emit_ledger,
                )
                payload = envelope
                status = str(envelope["status"])
                decision = str(envelope["decision"])
                summary = str(envelope["summary"])
            else:
                receipt = run_multimodal_qa_gate(
                    visual_path=args.visual,
                    audio_path=args.audio,
                    provenance=args.provenance,
                    enable_jev=bool(args.enable_jev),
                    jev_confidence_threshold=args.jev_threshold,
                    repo_root=args.repo_root,
                    ledger_provenance=args.ledger_provenance,
                    emit_ledger=emit_ledger,
                )
                payload = receipt.to_dict()
                status = receipt.status
                decision = receipt.decision
                summary = receipt.summary
        elif args.command == "validate-proof-bundle":
            bundle_path = Path(args.path)
            try:
                raw_text = bundle_path.read_text(encoding="utf-8")
            except OSError as exc:
                return _emit_error(f"Cannot read proof bundle file: {exc}", as_json=as_json)
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                return _emit_error(f"Malformed JSON in proof bundle: {exc}", as_json=as_json)
            if not isinstance(parsed, dict):
                return _emit_error("Proof bundle JSON root must be an object.", as_json=as_json)
            validation = validate_proof_bundle(parsed)
            payload = validation.to_dict()
            if as_json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            elif validation.valid:
                print(f"[PASS] {scrub_local_path(validation.summary)}")
            else:
                issue_codes = ", ".join(issue.code for issue in validation.issues)
                print(
                    f"[FAIL] {scrub_local_path(validation.summary)} ({issue_codes})",
                    file=sys.stderr,
                )
            return 0 if validation.valid else 1
        else:
            return _emit_error(f"Unknown command: {args.command}", as_json=as_json)
    except ValueError as exc:
        return _emit_error(str(exc), as_json=as_json)

    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"[{status}] decision={decision} {scrub_local_path(summary)}")
    return _status_exit_code(status)


if __name__ == "__main__":
    raise SystemExit(main())
