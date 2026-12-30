"""Drop-in CLI command cell: ``fractalpus host-governor``.

Exposes live OS CPU/RAM headroom admission checks backed by
``fractalpus.runtime.host_smoothness_governor``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.runtime.host_smoothness_governor import (
    DEFAULT_CPU_THRESHOLD_PCT,
    DEFAULT_RAM_THRESHOLD_PCT,
    DEFAULT_SAMPLE_INTERVAL_SECONDS,
    HostSmoothnessGovernor,
)


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--check",
        action="store_true",
        default=True,
        help="Run a live OS CPU/RAM headroom admission check (default).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON headroom telemetry and admission decision.",
    )
    parser.add_argument(
        "--cpu-threshold",
        type=float,
        default=DEFAULT_CPU_THRESHOLD_PCT,
        help=f"CPU admission threshold percentage (default: {DEFAULT_CPU_THRESHOLD_PCT}).",
    )
    parser.add_argument(
        "--ram-threshold",
        type=float,
        default=DEFAULT_RAM_THRESHOLD_PCT,
        help=f"RAM admission threshold percentage (default: {DEFAULT_RAM_THRESHOLD_PCT}).",
    )
    parser.add_argument(
        "--sample-interval",
        type=float,
        default=DEFAULT_SAMPLE_INTERVAL_SECONDS,
        help=(
            "CPU sampling interval in seconds "
            f"(default: {DEFAULT_SAMPLE_INTERVAL_SECONDS})."
        ),
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "host-governor",
        help="Check live OS CPU/RAM headroom admission via Host-Smoothness OS Governor.",
    )
    _add_arguments(p)
    p.set_defaults(func=cmd_host_governor)
    return p


def cmd_host_governor(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "as_json", False))
    try:
        governor = HostSmoothnessGovernor(
            cpu_threshold_pct=float(
                getattr(args, "cpu_threshold", DEFAULT_CPU_THRESHOLD_PCT)
            ),
            ram_threshold_pct=float(
                getattr(args, "ram_threshold", DEFAULT_RAM_THRESHOLD_PCT)
            ),
            sample_interval_seconds=float(
                getattr(args, "sample_interval", DEFAULT_SAMPLE_INTERVAL_SECONDS)
            ),
        )
        snapshot = governor.sample_headroom()
        decision = governor.evaluate_snapshot(snapshot)
    except Exception as exc:
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                    indent=2,
                )
            )
        else:
            print(
                f"host-governor error: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
        return 2

    payload: dict[str, Any] = {
        **asdict(decision),
        "source": snapshot.source,
    }
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        status = "admitted" if decision.admitted else "backpressure"
        print(
            f"host-governor status={status} cpu_pct={decision.cpu_pct:.2f}% "
            f"ram_pct={decision.ram_pct:.2f}% source={snapshot.source} "
            f"reason={decision.reason} wait_seconds={decision.wait_seconds}"
        )
    return 0 if decision.admitted else 1


COMMAND_SPEC = CommandSpec(
    name="host-governor",
    help="Check live OS CPU/RAM headroom admission via Host-Smoothness OS Governor.",
    register_parser=register_parser,
    handler=cmd_host_governor,
    group="runtime",
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus host-governor",
        description="Check live OS CPU/RAM headroom admission via Host-Smoothness OS Governor.",
    )
    _add_arguments(parser)
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    return cmd_host_governor(args)


if __name__ == "__main__":
    raise SystemExit(main())
