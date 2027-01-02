"""Drop-in CLI command cell for ``fractalpus rsi-gate-synth``."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.rsi.friction_gate_determinism_verifier import (
    verify_gate_outputs_determinism,
    verify_gate_synthesis_determinism,
)
from fractalpus.rsi.friction_gate_synthesizer import (
    DEFAULT_EXPIRES_AFTER_WAVES,
    DEFAULT_EXPIRY_DAYS,
    DEFAULT_STALE_LOCK_AGE_SECONDS,
    PreMergeGateSpec,
    format_check_report_text,
    format_synthesis_text,
    load_gate_specs,
    prune_gates,
    run_gate_checks,
    save_gate_specs,
    synthesize_pre_merge_gates,
)


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "rsi-gate-synth",
        help="Synthesize, prune, and run Reason+Expiry pre-merge gates from MAST friction logs",
    )
    action_subparsers = parser.add_subparsers(dest="rsi_gate_synth_action", required=True)

    synth_parser = action_subparsers.add_parser(
        "synthesize",
        help="Synthesize Reason+Expiry pre-merge gates from MAST friction logs",
    )
    synth_parser.add_argument(
        "--source",
        action="append",
        required=True,
        help="Source log/trace/ledger file or directory (repeatable)",
    )
    synth_parser.add_argument(
        "--min-occurrences",
        type=int,
        default=2,
        help="Minimum occurrences required to synthesize a gate (default: 2)",
    )
    synth_parser.add_argument(
        "--expiry-days",
        type=int,
        default=DEFAULT_EXPIRY_DAYS,
        help=f"Days until synthesized gates expire (default: {DEFAULT_EXPIRY_DAYS})",
    )
    synth_parser.add_argument(
        "--expiry-waves",
        type=int,
        default=DEFAULT_EXPIRES_AFTER_WAVES,
        help=f"Waves until synthesized gates expire (default: {DEFAULT_EXPIRES_AFTER_WAVES})",
    )
    synth_parser.add_argument(
        "--current-wave",
        type=int,
        default=0,
        help="Current wave number for expiry calculation (default: 0)",
    )
    synth_parser.add_argument(
        "--now-utc",
        default=None,
        help="Optional ISO-8601 UTC timestamp override",
    )
    synth_parser.add_argument(
        "--output",
        default=None,
        help="Optional path to write synthesized gate specs as JSON",
    )
    synth_parser.add_argument(
        "--prune",
        action="store_true",
        help="Prune expired gates from the synthesized set before output",
    )
    synth_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )

    check_parser = action_subparsers.add_parser(
        "check",
        help="Run pre-merge gate checks against a target root",
    )
    check_parser.add_argument(
        "--gates-file",
        default=None,
        help="Path to JSON file containing synthesized gate specs",
    )
    check_parser.add_argument(
        "--source",
        action="append",
        default=None,
        help="Optional sources to synthesize gates on the fly if --gates-file not given",
    )
    check_parser.add_argument(
        "--min-occurrences",
        type=int,
        default=2,
        help="Minimum occurrences when synthesizing on the fly (default: 2)",
    )
    check_parser.add_argument(
        "--target-root",
        default=".",
        help="Target repository root to check (default: current directory)",
    )
    check_parser.add_argument(
        "--stale-lock-age-seconds",
        type=float,
        default=DEFAULT_STALE_LOCK_AGE_SECONDS,
        help=(
            "Age threshold in seconds for stale lock checks "
            f"(default: {DEFAULT_STALE_LOCK_AGE_SECONDS})"
        ),
    )
    check_parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if any gate check fails",
    )
    check_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )

    prune_parser = action_subparsers.add_parser(
        "prune",
        help="Prune expired gates from a gate specs JSON file",
    )
    prune_parser.add_argument(
        "--gates-file",
        required=True,
        help="Path to JSON file containing gate specs",
    )
    prune_parser.add_argument(
        "--now-utc",
        default=None,
        help="Optional ISO-8601 UTC timestamp override",
    )
    prune_parser.add_argument(
        "--current-wave",
        type=int,
        default=None,
        help="Optional current wave number for wave-based expiry",
    )
    prune_parser.add_argument(
        "--write-back",
        action="store_true",
        help="Write the pruned active gates back to --gates-file",
    )
    prune_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )

    verify_parser = action_subparsers.add_parser(
        "verify-determinism",
        help="Verify synthesis determinism and Reason+Expiry invariants on gate specs",
    )
    verify_parser.add_argument(
        "--gates-file",
        default=None,
        help="Path to JSON file containing gate specs to validate",
    )
    verify_parser.add_argument(
        "--source",
        action="append",
        default=None,
        help="Source log/trace/ledger file or directory for repeated synthesis verification",
    )
    verify_parser.add_argument(
        "--min-occurrences",
        type=int,
        default=2,
        help="Minimum occurrences required to synthesize a gate (default: 2)",
    )
    verify_parser.add_argument(
        "--expiry-days",
        type=int,
        default=DEFAULT_EXPIRY_DAYS,
        help=f"Days until synthesized gates expire (default: {DEFAULT_EXPIRY_DAYS})",
    )
    verify_parser.add_argument(
        "--expiry-waves",
        type=int,
        default=DEFAULT_EXPIRES_AFTER_WAVES,
        help=f"Waves until synthesized gates expire (default: {DEFAULT_EXPIRES_AFTER_WAVES})",
    )
    verify_parser.add_argument(
        "--current-wave",
        type=int,
        default=0,
        help="Current wave number for expiry verification (default: 0)",
    )
    verify_parser.add_argument(
        "--now-utc",
        default=None,
        help="Optional ISO-8601 UTC timestamp override",
    )
    verify_parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if verification fails",
    )
    verify_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output",
    )

    parser.set_defaults(func=cmd_rsi_gate_synth)
    return parser


def _handle_synthesize(args: argparse.Namespace) -> int:
    payload = synthesize_pre_merge_gates(
        sources=args.source,
        min_occurrences=args.min_occurrences,
        expiry_days=args.expiry_days,
        expiry_waves=args.expiry_waves,
        current_wave=args.current_wave,
        now_utc=args.now_utc,
        prune=args.prune,
    )

    if args.output:
        save_gate_specs(args.output, payload)

    if args.as_json:
        out = dict(payload)
        if args.output:
            out["output"] = args.output
        print(json.dumps(out, indent=2, sort_keys=True))
    else:
        print(format_synthesis_text(payload))
        if args.prune and "prune_report" in payload:
            pr = payload["prune_report"]
            print(
                f"Pruned gates: {pr.get('expired_count', 0)} expired, "
                f"{pr.get('superseded_count', 0)} superseded"
            )
        if args.output:
            print(f"Wrote {len(payload.get('gates') or ())} gate(s) to {args.output}")
    return 0


def _handle_check(args: argparse.Namespace) -> int:
    if args.gates_file:
        gates = load_gate_specs(args.gates_file)
    elif args.source:
        synth_payload = synthesize_pre_merge_gates(
            sources=args.source,
            min_occurrences=args.min_occurrences,
        )
        gates = [
            PreMergeGateSpec.from_dict(g)
            for g in (synth_payload.get("gates") or ())
            if isinstance(g, dict)
        ]
    else:
        gates = []

    report = run_gate_checks(
        gates,
        target_root=args.target_root,
        stale_lock_age_seconds=args.stale_lock_age_seconds,
    )

    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(format_check_report_text(report))

    if args.strict and not report.passed:
        return 1
    return 0


def _handle_prune(args: argparse.Namespace) -> int:
    gates = load_gate_specs(args.gates_file)
    prune_report = prune_gates(
        gates,
        now_utc=args.now_utc,
        current_wave=args.current_wave,
    )
    if args.write_back:
        save_gate_specs(args.gates_file, {"gates": [g.to_dict() for g in prune_report.active]})

    if args.as_json:
        payload = {
            "gates_file": args.gates_file,
            "written_back": bool(args.write_back),
            **prune_report.to_dict(),
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"Pruned {len(prune_report.pruned)} gate(s) "
            f"({prune_report.expired_count} expired, {prune_report.superseded_count} superseded); "
            f"{prune_report.active_count} active gate(s) remaining"
            + (f" (updated {args.gates_file})" if args.write_back else "")
        )
    return 0


def _handle_verify_determinism(args: argparse.Namespace) -> int:
    if args.source:
        now_utc = args.now_utc or "2026-12-12T00:00:00Z"
        report = verify_gate_synthesis_determinism(
            [args.source],
            now_utc=now_utc,
            min_occurrences=args.min_occurrences,
            expiry_days=args.expiry_days,
            expiry_waves=args.expiry_waves,
            current_wave=args.current_wave,
        )
    elif args.gates_file:
        gates = load_gate_specs(args.gates_file)
        report = verify_gate_outputs_determinism(
            [gates],
            now_utc=args.now_utc,
            current_wave=args.current_wave,
        )
    else:
        report = verify_gate_outputs_determinism(
            [[]],
            now_utc=args.now_utc,
            current_wave=args.current_wave,
        )

    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(report.format_text())

    if args.strict and not report.passed:
        return 1
    return 0


def cmd_rsi_gate_synth(args: argparse.Namespace) -> int:
    action = getattr(args, "rsi_gate_synth_action", None)
    if action == "synthesize":
        return _handle_synthesize(args)
    if action == "check":
        return _handle_check(args)
    if action == "prune":
        return _handle_prune(args)
    if action == "verify-determinism":
        return _handle_verify_determinism(args)
    raise ValueError(f"Unknown rsi-gate-synth action: {action!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rsi-gate-synth")
    subparsers = parser.add_subparsers(dest="_cmd")
    cmd_parser = register_parser(subparsers)
    args = cmd_parser.parse_args(argv)
    return cmd_rsi_gate_synth(args)


COMMAND_SPEC = CommandSpec(
    name="rsi-gate-synth",
    help="Synthesize, prune, and run Reason+Expiry pre-merge gates from MAST friction logs",
    register_parser=register_parser,
    handler=cmd_rsi_gate_synth,
    group="rsi",
)


if __name__ == "__main__":
    raise SystemExit(main())
