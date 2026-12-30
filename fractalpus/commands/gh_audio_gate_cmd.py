"""Drop-in CLI command cell: ``fractalpus gh-audio-gate``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.audio_quality_gate import (
    AUDIO_QUALITY_GATE_EXIT_CODE,
    AudioCaptureProvenance,
    evaluate_directory,
    evaluate_wav_file,
    format_quality_report,
)


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-audio-gate",
        help="Read-only WAV spectral & structural audio quality gate (exit 3 on fail-closed).",
    )
    sub = parser.add_subparsers(dest="audio_gate_action", required=True)

    p_check = sub.add_parser("check", help="Evaluate a single PCM WAV file.")
    p_check.add_argument("wav_path", help="Path to the WAV file to evaluate.")
    p_check.add_argument("--process-name", default="", help="Capture source process name.")
    p_check.add_argument("--pid", type=int, default=None, help="Capture source process ID.")
    p_check.add_argument("--session-id", default="", help="Capture session identifier.")
    p_check.add_argument("--json", action="store_true", help="Emit machine-readable JSON receipt.")

    p_batch = sub.add_parser("batch", help="Evaluate all WAV files in a directory.")
    p_batch.add_argument("dir", help="Directory containing WAV files.")
    p_batch.add_argument("--recursive", action="store_true", help="Scan subdirectories recursively.")
    p_batch.add_argument("--json", action="store_true", help="Emit machine-readable JSON report.")

    p_report = sub.add_parser("report", help="Report on a WAV file, receipt JSON, or directory.")
    p_report.add_argument("path", help="Path to a WAV file, receipt JSON file, or directory.")
    p_report.add_argument("--json", action="store_true", help="Emit machine-readable JSON report.")

    parser.set_defaults(func=cmd_gh_audio_gate)
    return parser


def _handle_check(args: argparse.Namespace) -> int:
    prov = None
    if args.process_name or args.pid is not None or args.session_id:
        prov = AudioCaptureProvenance(
            process_name=args.process_name,
            pid=args.pid,
            session_id=args.session_id,
        )
    receipt = evaluate_wav_file(Path(args.wav_path).expanduser(), provenance=prov)
    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2, sort_keys=True))
    elif receipt.passed:
        score = receipt.metrics.composite_score if receipt.metrics else 0.0
        print(f"PASS file={receipt.file_name} composite_score={score:.4f}")
    else:
        print(
            f"FAIL_CLOSED (exit {AUDIO_QUALITY_GATE_EXIT_CODE}) file={receipt.file_name} "
            f"reasons={','.join(receipt.failure_reasons)}",
            file=sys.stderr,
        )
    return 0 if receipt.passed else AUDIO_QUALITY_GATE_EXIT_CODE


def _handle_batch(args: argparse.Namespace) -> int:
    report = evaluate_directory(Path(args.dir).expanduser(), recursive=bool(args.recursive))
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    elif report.get("all_passed"):
        print(f"PASS total={report['total']} passed={report['passed']} failed={report['failed']}")
    else:
        print(
            f"FAIL_CLOSED (exit {AUDIO_QUALITY_GATE_EXIT_CODE}) "
            f"total={report['total']} passed={report['passed']} failed={report['failed']}",
            file=sys.stderr,
        )
    return 0 if report.get("all_passed") else AUDIO_QUALITY_GATE_EXIT_CODE


def _handle_report(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser()
    if target.is_dir():
        report = evaluate_directory(target)
        ok = bool(report.get("all_passed"))
    elif target.is_file() and target.suffix.lower() == ".json":
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {"verdict": "FAIL_CLOSED", "passed": False, "failure_reasons": ["INVALID_RECEIPT_JSON"]}
        report = payload
        ok = bool(payload.get("passed", payload.get("all_passed", False)))
    else:
        receipt = evaluate_wav_file(target)
        report = format_quality_report([receipt])
        ok = receipt.passed

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        verdict = "PASS" if ok else "FAIL_CLOSED"
        print(f"{verdict} path={target}")
    return 0 if ok else AUDIO_QUALITY_GATE_EXIT_CODE


def cmd_gh_audio_gate(args: argparse.Namespace) -> int:
    action = getattr(args, "audio_gate_action", "")
    if action == "check":
        return _handle_check(args)
    if action == "batch":
        return _handle_batch(args)
    if action == "report":
        return _handle_report(args)
    print(f"Unknown gh-audio-gate action: {action}", file=sys.stderr)
    return AUDIO_QUALITY_GATE_EXIT_CODE


COMMAND_SPEC = CommandSpec(
    name="gh-audio-gate",
    help="Read-only WAV spectral & structural audio quality gate.",
    register_parser=register_parser,
    handler=cmd_gh_audio_gate,
    group="ghost-hands",
)
