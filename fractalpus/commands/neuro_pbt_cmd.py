"""Cellular CLI command: ``fractalpus neuro-pbt``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.neuro_pbt.runner import run_pbt_suite
from fractalpus.neuro_pbt.synthesizer import render_pbt_harness, synthesize_invariants


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "neuro-pbt",
        help="Neuro-symbolic spec-to-PBT invariant synthesizer & shrinking runner",
    )
    nested = parser.add_subparsers(dest="neuro_pbt_action")

    p_synth = nested.add_parser("synth", help="Synthesize property-based invariants from a Python module")
    p_synth.add_argument("target", help="Path to target Python file")
    p_synth.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    p_synth.add_argument("--emit-harness", dest="emit_harness", default=None, help="Write standalone PBT harness to file")
    p_synth.add_argument("--no-jev", action="store_true", dest="no_jev", help="Disable hosted Jev semantic augmentation")

    p_run = nested.add_parser("run", help="Synthesize and execute PBT invariants with counterexample shrinking")
    p_run.add_argument("target", help="Path to target Python file")
    p_run.add_argument("--trials", type=int, default=50, help="Number of trials per invariant")
    p_run.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")
    p_run.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    p_run.add_argument("--no-jev", action="store_true", dest="no_jev", help="Disable hosted Jev semantic augmentation")

    parser.set_defaults(func=cmd_neuro_pbt)
    return parser


def cmd_neuro_pbt(args: Any) -> int:
    action = getattr(args, "neuro_pbt_action", None)
    if action == "synth":
        target = Path(args.target)
        if not target.is_file():
            print(f"Error: target file not found: {target}")
            return 2
        res = synthesize_invariants(target, use_jev=not bool(args.no_jev))
        if args.emit_harness:
            out_path = Path(args.emit_harness)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(render_pbt_harness(res.specs, str(target.resolve())), encoding="utf-8")
        if args.as_json:
            print(json.dumps(res.to_dict(), indent=2))
        else:
            print(f"Synthesized {len(res.specs)} invariants from {target} (mode={res.extraction_mode})")
            for spec in res.specs:
                print(f"  - [{spec.kind}] {spec.name}: {spec.description}")
        return 0

    if action == "run":
        target = Path(args.target)
        if not target.is_file():
            print(f"Error: target file not found: {target}")
            return 2
        report = run_pbt_suite(
            target,
            trials=int(args.trials),
            seed=int(args.seed),
            use_jev=not bool(args.no_jev),
        )
        if args.as_json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(
                f"Neuro-PBT run: passed={report.passed} failed={report.failed} "
                f"trials={report.trials} seed={report.seed} mode={report.extraction_mode}"
            )
            for ce in report.counterexamples:
                print(
                    f"  FAIL {ce.spec_name} ({ce.kind}): {ce.error} | "
                    f"minimal={ce.minimal_counterexample} (shrink_steps={ce.shrink_steps})"
                )
        return 0 if report.ok else 1

    print("Usage: fractalpus neuro-pbt {synth|run} <target.py> [options]")
    return 2


COMMAND_SPEC = CommandSpec(
    name="neuro-pbt",
    help="Neuro-symbolic spec-to-PBT invariant synthesizer & shrinking runner",
    register_parser=register_parser,
    handler=cmd_neuro_pbt,
    group="testing",
)
