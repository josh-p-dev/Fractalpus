"""Drop-in CLI command cell: ``fractalpus world-fabric-live``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.world_fabric_telemetry import (
    DEFAULT_OUTPUT_PATH,
    run_live_telemetry_session,
)

_HELP_TEXT = "Stream live Shared World-State Fabric telemetry and superlinear scaling metrics."


def _parse_tiers(raw: str) -> list[int]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ValueError("tiers must contain at least one positive integer")
    tiers = [int(p) for p in parts]
    if any(t < 1 for t in tiers):
        raise ValueError(f"all tier seat counts must be >= 1, got {tiers}")
    return tiers


def _validate_positive(name: str, value: int) -> int:
    if value < 1:
        raise ValueError(f"{name} must be >= 1, got {value}")
    return value


def _validate_non_negative(name: str, value: int) -> int:
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--tiers",
        type=str,
        default="1,10,50",
        help="Comma-separated concurrent seat counts (default: 1,10,50).",
    )
    parser.add_argument(
        "--ticks",
        type=int,
        default=1,
        help="Number of live telemetry snapshot ticks to emit (default: 1).",
    )
    parser.add_argument(
        "--interval-ms",
        type=int,
        default=250,
        help="Interval in milliseconds between ticks (default: 250).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the signed telemetry receipt as JSON to stdout.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help=f"Path to write signed telemetry receipt JSON (default: {DEFAULT_OUTPUT_PATH}).",
    )


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser("world-fabric-live", help=_HELP_TEXT)
    _add_arguments(p)
    p.set_defaults(func=cmd_world_fabric_live)
    return p


def _format_pct(value: object) -> str:
    if isinstance(value, (int, float)):
        return f"{value * 100:.1f}%"
    return "n/a"


def _format_cost(value: object) -> str:
    if isinstance(value, (int, float)):
        return f"${value:.6f}"
    return "n/a"


def _format_human(snapshot: dict[str, Any]) -> str:
    compute_ms = snapshot.get("compute_latency_ms")
    latency_str = f"{compute_ms:.2f}ms" if isinstance(compute_ms, (int, float)) else "n/a"
    lines = [
        "Shared World-State Fabric — Live Telemetry Dashboard",
        f"Vision Model: {snapshot.get('vision_model_slug', 'unknown')}",
        f"Hosted Jev Endpoint: {snapshot.get('hosted_jev_endpoint', 'unknown')}",
        f"Snapshot SHA256: {snapshot.get('snapshot_sha256', '')}",
        f"Compute Latency: {latency_str} (target <50ms)",
    ]
    tiers = snapshot.get("tiers")
    if isinstance(tiers, list):
        for tier in tiers:
            if not isinstance(tier, dict):
                continue
            seats = tier.get("seat_count", tier.get("seats", "?"))
            age_ms = tier.get("median_state_age_ms", "n/a")
            dirty_rate = _format_pct(tier.get("dirty_tile_hit_rate"))
            jev_cache_rate = _format_pct(tier.get("jev_vision_cache_hit_rate"))
            zero_dollar_rate = _format_pct(tier.get("zero_dollar_hit_rate"))
            graduations = tier.get("smartscript_graduations", 0)
            cost_per_agent = _format_cost(tier.get("effective_cost_per_agent_usd"))
            hosted_calls = tier.get("hosted_jev_calls", 0)
            local_hits = tier.get("local_zero_dollar_hits", 0)
            lines.append(
                f"  - seats={seats}: "
                f"age_ms={age_ms} "
                f"dirty_tile_hit_rate={dirty_rate} "
                f"jev_vision_cache_hit_rate={jev_cache_rate} "
                f"zero_dollar_hit_rate={zero_dollar_rate} "
                f"smartscript_graduations={graduations} "
                f"cost/agent={cost_per_agent} "
                f"hosted_jev_calls={hosted_calls} vs local_zero_dollar_hits={local_hits}"
            )
    verified = snapshot.get("superlinear_network_effect_verified")
    lines.append(f"Superlinear network effect verified: {bool(verified)}")
    return "\n".join(lines)


def cmd_world_fabric_live(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "as_json", False))
    try:
        tiers = _parse_tiers(str(getattr(args, "tiers", "1,10,50")))
        ticks = _validate_positive("ticks", int(getattr(args, "ticks", 1)))
        interval_ms = _validate_non_negative("interval-ms", int(getattr(args, "interval_ms", 250)))
        output_path = Path(getattr(args, "output", DEFAULT_OUTPUT_PATH))
        snapshot = run_live_telemetry_session(
            tiers=tiers,
            ticks=ticks,
            interval_ms=interval_ms,
            output_path=output_path,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, indent=2))
        else:
            print(f"world-fabric-live failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(snapshot, indent=2, sort_keys=True, default=str))
    else:
        print(_format_human(snapshot))
    return 0


COMMAND_SPEC = CommandSpec(
    name="world-fabric-live",
    help=_HELP_TEXT,
    register_parser=register_parser,
    handler=cmd_world_fabric_live,
    group="diagnostics",
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus world-fabric-live",
        description=_HELP_TEXT,
    )
    _add_arguments(parser)
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    return cmd_world_fabric_live(args)


if __name__ == "__main__":
    raise SystemExit(main())
