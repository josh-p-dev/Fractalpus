"""Drop-in CLI command cell: ``fractalpus world-fabric-bench``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.shared_world_fabric_bench import (
    run_superlinear_fabric_benchmark,
)


def _parse_tiers(raw: str) -> list[int]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ValueError("tiers must contain at least one positive integer")
    tiers = [int(p) for p in parts]
    if any(t < 1 for t in tiers):
        raise ValueError(f"all tier seat counts must be >= 1, got {tiers}")
    return tiers


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--tiers",
        type=str,
        default="1,10,50,100",
        help="Comma-separated concurrent seat counts (default: 1,10,50,100).",
    )
    parser.add_argument(
        "--ops-per-seat",
        type=int,
        default=40,
        help="Number of lease/lookup/publish ops per seat (default: 40).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory to write shared_world_fabric_superlinear_receipt.json.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the signed benchmark receipt as JSON to stdout.",
    )
    parser.add_argument(
        "--live-jev",
        action="store_true",
        default=False,
        help="Probe live hosted Jev API configuration when JEV_API_KEY is set.",
    )


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "world-fabric-bench",
        help="Run the Shared World-State Fabric superlinear scaling benchmark.",
    )
    _add_arguments(p)
    p.set_defaults(func=cmd_world_fabric_bench)
    return p


def _format_human(receipt: dict[str, object]) -> str:
    lines = [
        f"Shared World-State Fabric Superlinear Benchmark ({receipt.get('jev_accounting_mode', 'unknown')})",
        f"Vision Model: {receipt.get('vision_model_slug', 'unknown')}",
        f"Receipt SHA256: {receipt.get('receipt_sha256', '')}",
    ]
    tiers = receipt.get("tiers")
    if isinstance(tiers, list):
        for tier in tiers:
            if isinstance(tier, dict):
                lines.append(
                    f"  - seats={tier.get('seat_count')}: "
                    f"ops/s={tier.get('aggregate_ops_per_sec')} "
                    f"hit_rate={tier.get('sub_1ms_zero_dollar_hit_rate')} "
                    f"cost/agent=${tier.get('per_agent_cost_usd')} "
                    f"age_ms={tier.get('median_state_freshness_age_ms')} "
                    f"corruptions={tier.get('lease_corruptions')}"
                )
    proof = receipt.get("monotonic_superlinear_proof")
    if isinstance(proof, dict):
        lines.append(f"All 4 axes improved: {proof.get('all_four_axes_improved')}")
    return "\n".join(lines)


def cmd_world_fabric_bench(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "as_json", False))
    try:
        tiers = _parse_tiers(str(getattr(args, "tiers", "1,10,50,100")))
        receipt = run_superlinear_fabric_benchmark(
            tiers=tiers,
            ops_per_seat=int(getattr(args, "ops_per_seat", 40)),
            output_dir=getattr(args, "output_dir", None),
            live_jev=bool(getattr(args, "live_jev", False)),
        )
    except (OSError, RuntimeError, ValueError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, indent=2))
        else:
            print(f"world-fabric-bench failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(receipt, indent=2, sort_keys=True, default=str))
    else:
        print(_format_human(receipt))
    return 0


COMMAND_SPEC = CommandSpec(
    name="world-fabric-bench",
    help="Run the Shared World-State Fabric superlinear scaling benchmark.",
    register_parser=register_parser,
    handler=cmd_world_fabric_bench,
    group="diagnostics",
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus world-fabric-bench",
        description="Run the Shared World-State Fabric superlinear scaling benchmark.",
    )
    _add_arguments(parser)
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    return cmd_world_fabric_bench(args)


if __name__ == "__main__":
    raise SystemExit(main())
