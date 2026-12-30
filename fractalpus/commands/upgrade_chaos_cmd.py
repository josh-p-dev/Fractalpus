"""Self-registering CLI cell for ``fractalpus upgrade-chaos``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.upgrade_cells.upgrade_chaos_crucible import (
    ALL_SCENARIOS,
    run_upgrade_chaos_crucible,
)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "upgrade-chaos",
        help="Run isolated upgrade chaos crucible fault-injection scenarios.",
    )
    parser.add_argument(
        "--scenario",
        action="append",
        choices=("all", *ALL_SCENARIOS),
        default=None,
        help="Scenario(s) to run (repeatable; defaults to all).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit full JSON report to stdout.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional file path to write the JSON report.",
    )
    parser.set_defaults(func=cmd_upgrade_chaos)
    return parser


def cmd_upgrade_chaos(args: argparse.Namespace) -> int:
    scenarios = getattr(args, "scenario", None)
    report = run_upgrade_chaos_crucible(scenarios=scenarios)
    report_json = json.dumps(report, indent=2)

    output_path = getattr(args, "output", None)
    if output_path:
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(report_json + "\n", encoding="utf-8")

    if getattr(args, "json", False):
        print(report_json)
    else:
        status = "PASS" if report["ok"] else "FAIL"
        print(
            f"[upgrade-chaos] {status} | passed={report['scenarios_passed']}/"
            f"{len(report['scenarios'])} | nul_files={report['total_nul_files']}"
        )
        for item in report["scenarios"]:
            s_status = "OK" if item["ok"] else "FAIL"
            print(
                f"  - {item['name']}: {s_status} "
                f"(intact={item['prior_state_intact']}, "
                f"retry={item['retry_converged']}, "
                f"nul={item['nul_files_found']})"
            )

    return 0 if report["ok"] else 1


COMMAND_SPEC = CommandSpec(
    name="upgrade-chaos",
    help="Run isolated upgrade chaos crucible fault-injection scenarios.",
    register_parser=register_parser,
    handler=cmd_upgrade_chaos,
    group="upgrade",
)
