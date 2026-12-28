"""Cellular CLI command: ``fractalpus persona-race --live`` (Issue #3383).

Runs the 4-arm divergent synthesis, mandatory ``+++++`` Placebo control,
Table-II SD & reliability ``(V - W/10)/V``, and 20-case seeded-flaw
anti-sycophancy oracle.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def cmd_persona_race(args: argparse.Namespace) -> int:
    from fractalpus.specialization.bai_racing import run_persona_oracle_probe
    from fractalpus.specialization.live_persona_oracle import (
        run_table2_persona_sensitivity_pilot,
    )

    repo_root = Path(getattr(args, "repo_root", ".") or ".").resolve()
    allow_live: str | bool = "auto" if bool(getattr(args, "live", False)) else False
    receipt_arg = getattr(args, "receipt_path", None)
    ledger_arg = getattr(args, "negative_ledger_path", None)
    min_effective_n = int(getattr(args, "min_effective_n", 20))
    min_catch_rate = float(getattr(args, "min_catch_rate", 0.85))
    json_out = bool(getattr(args, "json_out", False))

    if bool(getattr(args, "pilot", False)):
        pilot_receipt_arg = getattr(args, "pilot_receipt_path", None)
        n_pairs = int(getattr(args, "n_pairs", 16))
        k_repeats = int(getattr(args, "k_repeats", 10))
        target_model = getattr(args, "target_model", None)
        pilot_result: dict[str, Any] = run_table2_persona_sensitivity_pilot(
            n_pairs=n_pairs,
            k_repeats=k_repeats,
            allow_live_clients=allow_live,
            target_model=target_model,
            receipt_path=pilot_receipt_arg,
            repo_root=repo_root,
        )
        if json_out:
            print(json.dumps(pilot_result, indent=2))
        else:
            print(
                f"persona-race --pilot model={pilot_result['target_model']} "
                f"n_pairs={pilot_result['n_pairs']} k={pilot_result['k_repeats']} "
                f"V={pilot_result['V']:.6f} W={pilot_result['W']:.6f} "
                f"persona_sd={pilot_result['persona_sd']:.4f} "
                f"reliability={pilot_result['reliability']:.4f} "
                f"sigma={pilot_result['sigma']:.4f} "
                f"calls={pilot_result['total_calls']} "
                f"receipt={pilot_result['receipt_path']}"
            )
            if pilot_result["warnings"]:
                print("  warnings=" + ", ".join(pilot_result["warnings"]))
        return (
            0
            if (
                bool(pilot_result.get("valid", False))
                and not bool(pilot_result.get("low_persona_sensitivity", True))
            )
            else 1
        )

    result: dict[str, Any] = run_persona_oracle_probe(
        allow_live_clients=allow_live,
        receipt_path=receipt_arg,
        negative_ledger_path=ledger_arg,
        min_effective_n=min_effective_n,
        min_flaw_catch_rate=min_catch_rate,
        repo_root=repo_root,
    )

    if json_out:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"persona-race verdict={result['verdict']} "
            f"E_n={result['effective_n']}/{result['min_effective_n']} "
            f"orion_mean={result['orion_mean']:.4f} "
            f"placebo_mean={result['placebo_mean']:.4f} "
            f"delta={result['orion_minus_placebo_delta']:+.4f} "
            f"catch_rate={result['orion_flaw_catch_rate']:.2%} "
            f"reliability={result['table2_reliability']['reliability']:.4f} "
            f"receipt={result['receipt_path']}"
        )
        if result["falsification_reasons"]:
            print(
                "  falsification_reasons="
                + ", ".join(result["falsification_reasons"])
            )

    return 0 if result["verdict"] == "PASS" else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "persona-race",
        help="Run the 4-arm divergent synthesis & seeded-flaw anti-sycophancy oracle.",
    )
    p.add_argument(
        "--live",
        action="store_true",
        help="Enable live OpenRouter (:floor) + hosted jev-1.16.0 scoring (auto-detects keys).",
    )
    p.add_argument(
        "--repo-root",
        default=".",
        help="Repository root for default .ops/specialization/ output paths.",
    )
    p.add_argument(
        "--receipt-path",
        default=None,
        help="Override persona_race_live_receipt.json output path.",
    )
    p.add_argument(
        "--negative-ledger-path",
        default=None,
        help="Override negative_ledger.jsonl output path.",
    )
    p.add_argument(
        "--min-effective-n",
        type=int,
        default=20,
        help="Minimum paired observations (E_n) required before PASS verdict.",
    )
    p.add_argument(
        "--min-catch-rate",
        type=float,
        default=0.85,
        help="Minimum Orion seeded P0 flaw catch rate required for PASS verdict.",
    )
    p.add_argument(
        "--pilot",
        action="store_true",
        help="Run the #3382 Table-II target-model persona sensitivity pilot.",
    )
    p.add_argument(
        "--pilot-receipt-path",
        default=None,
        help="Override persona_sensitivity_pilot.json output path.",
    )
    p.add_argument(
        "--n-pairs",
        type=int,
        default=16,
        help="Number of stratified persona pairs for --pilot (default: 16).",
    )
    p.add_argument(
        "--k-repeats",
        type=int,
        default=10,
        help="Number of repeats per persona pair for --pilot (default: 10).",
    )
    p.add_argument(
        "--target-model",
        default=None,
        help="Optional target model identifier recorded in the --pilot receipt.",
    )
    p.add_argument(
        "--json",
        dest="json_out",
        action="store_true",
        help="Emit machine-readable JSON receipt to stdout.",
    )
    p.set_defaults(func=cmd_persona_race)
    return p


COMMAND_SPEC = CommandSpec(
    name="persona-race",
    help="Run the 4-arm divergent synthesis & seeded-flaw anti-sycophancy oracle.",
    register_parser=register_parser,
    handler=cmd_persona_race,
    group="specialization",
)
