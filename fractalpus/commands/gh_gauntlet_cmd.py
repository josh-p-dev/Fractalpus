"""Cellular CLI command: ``fractalpus gh-gauntlet``.

Drop-in CLI cell registered via :class:`fractalpus.commands.CommandSpec` for
running the Ghost Hands Zero-AXTree Multi-App Adversarial Dogfood Gauntlet.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.zero_axtree_gauntlet import (
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_DEFECTS_JSONL,
    DEFAULT_LATENCY_SLA_MS,
    PROVENANCE_LIVE_HDESK,
    PROVENANCE_SYNTHETIC_HEADLESS,
    SCENARIO_NAMES,
    FaultInjectionConfig,
    ZeroAxTreeGauntlet,
)


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the ``fractalpus gh-gauntlet`` subcommand parser."""
    parser = subparsers.add_parser(
        "gh-gauntlet",
        help="Run Ghost Hands zero-AXTree multi-app adversarial dogfood gauntlet",
    )
    parser.add_argument(
        "--mode",
        choices=(PROVENANCE_SYNTHETIC_HEADLESS, PROVENANCE_LIVE_HDESK),
        default=PROVENANCE_SYNTHETIC_HEADLESS,
        help="Execution provenance mode (defaults to honest synthetic_headless).",
    )
    parser.add_argument(
        "--scenarios",
        default="all",
        help=f"Comma-separated scenario packs or 'all' ({','.join(SCENARIO_NAMES)}).",
    )
    parser.add_argument(
        "--defects-out",
        default=str(DEFAULT_DEFECTS_JSONL),
        help="Path to Friction-to-PR deduplicated defects JSONL store.",
    )
    parser.add_argument(
        "--artifacts-dir",
        default=str(DEFAULT_ARTIFACTS_DIR),
        help="Private artifacts directory (must be inside .ops/captures/ or OS temp).",
    )
    parser.add_argument(
        "--latency-sla-ms",
        type=float,
        default=DEFAULT_LATENCY_SLA_MS,
        help="Per-scenario latency SLA in milliseconds.",
    )
    parser.add_argument(
        "--inject-click-miss",
        action="store_true",
        help="Inject a canvas click-miss fault to verify defect emission.",
    )
    parser.add_argument(
        "--inject-modal-bleed",
        action="store_true",
        help="Inject a Win32 P0 modal-bleed fault to verify chaos detection.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print structured JSON report to stdout.",
    )
    parser.set_defaults(func=cmd_gh_gauntlet)
    return parser


def cmd_gh_gauntlet(args: argparse.Namespace) -> int:
    """Execute the Ghost Hands zero-AXTree adversarial dogfood gauntlet."""
    raw_scenarios = str(getattr(args, "scenarios", "all") or "all").strip()
    if raw_scenarios.lower() == "all":
        selected = None
    else:
        selected = [s.strip() for s in raw_scenarios.split(",") if s.strip()]

    faults = FaultInjectionConfig(
        inject_click_miss=bool(getattr(args, "inject_click_miss", False)),
        inject_modal_bleed=bool(getattr(args, "inject_modal_bleed", False)),
    )

    gauntlet = ZeroAxTreeGauntlet(
        mode=str(getattr(args, "mode", PROVENANCE_SYNTHETIC_HEADLESS)),
        defects_jsonl=str(getattr(args, "defects_out", DEFAULT_DEFECTS_JSONL)),
        artifacts_dir=str(getattr(args, "artifacts_dir", DEFAULT_ARTIFACTS_DIR)),
        latency_sla_ms=float(getattr(args, "latency_sla_ms", DEFAULT_LATENCY_SLA_MS)),
        faults=faults,
    )
    report = gauntlet.run(scenarios=selected)

    if getattr(args, "as_json", False):
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
    else:
        status = "PASS" if report.passed else "FAIL"
        print(
            f"[gh-gauntlet] {status} | provenance={report.provenance} | "
            f"scenarios={len(report.scenarios)} | "
            f"defects_emitted={report.defects_emitted} | "
            f"defects_deduped={report.defects_deduplicated} | "
            f"exit_code={report.exit_code}"
        )
    return int(report.exit_code)


COMMAND_SPEC = CommandSpec(
    name="gh-gauntlet",
    help="Run Ghost Hands zero-AXTree multi-app adversarial dogfood gauntlet",
    register_parser=register_parser,
    handler=cmd_gh_gauntlet,
    group="ghost-hands",
)

__all__ = ["COMMAND_SPEC", "register_parser", "cmd_gh_gauntlet"]
