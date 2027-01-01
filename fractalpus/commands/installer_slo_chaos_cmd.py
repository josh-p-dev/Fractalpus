"""Cellular CLI command cell for ``fractalpus installer-slo-chaos``."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.onboarding.installer_slo_chaos_suite import (
    DEFAULT_INSTALL_SLO_BUDGET_MS,
    DEFAULT_ROLLBACK_SLO_MS,
    run_installer_slo_chaos_suite,
)


def register_parser(subparsers: Any) -> Any:
    """Register the ``installer-slo-chaos`` CLI subcommand parser."""
    parser = subparsers.add_parser(
        "installer-slo-chaos",
        help="Run the 3-OS installer & upgrade fault-injection SLO chaos suite.",
    )
    sub = parser.add_subparsers(dest="installer_slo_chaos_action", required=True)

    p_run = sub.add_parser("run", help="Execute all 4 installer fault-injection scenarios.")
    p_run.add_argument(
        "--root",
        default=None,
        help="Optional working root directory (defaults to a fresh temporary directory).",
    )
    p_run.add_argument(
        "--rollback-slo-ms",
        type=float,
        default=DEFAULT_ROLLBACK_SLO_MS,
        help=f"Maximum allowed N-1 rollback latency in ms (default: {DEFAULT_ROLLBACK_SLO_MS}).",
    )
    p_run.add_argument(
        "--install-slo-budget-ms",
        type=float,
        default=DEFAULT_INSTALL_SLO_BUDGET_MS,
        help=(
            "Maximum allowed total suite elapsed latency in ms "
            f"(default: {DEFAULT_INSTALL_SLO_BUDGET_MS})."
        ),
    )
    p_run.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit structured JSON report to stdout.",
    )

    parser.set_defaults(func=cmd_installer_slo_chaos)
    return parser


def _emit(report: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(report, sort_keys=True, indent=2))
        return
    status = "PASS" if report["all_passed"] else "FAIL"
    print(
        f"[installer-slo-chaos] {status} | "
        f"passed={report['scenarios_passed']}/{report['scenarios_total']} | "
        f"rollback_ms={report['rollback_ms']:.3f}/{report['rollback_slo_ms']:.1f} | "
        f"install_slo_ms={report['install_slo_ms']:.3f}/{report['install_slo_budget_ms']:.1f}"
    )
    for item in report["scenarios"]:
        s_status = "OK" if item["passed"] else "FAIL"
        print(f"  - {item['name']}: {s_status} ({item['elapsed_ms']:.3f}ms) — {item['detail']}")


def cmd_installer_slo_chaos(args: argparse.Namespace) -> int:
    """Execute the ``installer-slo-chaos`` CLI command."""
    action = getattr(args, "installer_slo_chaos_action", "")
    as_json = bool(getattr(args, "json_output", False))

    if action != "run":
        _emit(
            {
                "all_passed": False,
                "scenarios": [],
                "scenarios_passed": 0,
                "scenarios_total": 0,
                "rollback_ms": 0.0,
                "install_slo_ms": 0.0,
                "rollback_slo_ms": float(DEFAULT_ROLLBACK_SLO_MS),
                "install_slo_budget_ms": float(DEFAULT_INSTALL_SLO_BUDGET_MS),
                "failure_reasons": [f"Unknown installer-slo-chaos action: {action!r}"],
            },
            as_json,
        )
        return 2

    root_arg = getattr(args, "root", None)
    rollback_slo_ms = float(getattr(args, "rollback_slo_ms", DEFAULT_ROLLBACK_SLO_MS))
    install_slo_budget_ms = float(
        getattr(args, "install_slo_budget_ms", DEFAULT_INSTALL_SLO_BUDGET_MS)
    )

    if root_arg is not None:
        report = run_installer_slo_chaos_suite(
            Path(root_arg),
            rollback_slo_ms=rollback_slo_ms,
            install_slo_budget_ms=install_slo_budget_ms,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="fp_installer_slo_chaos_") as tmp_dir:
            report = run_installer_slo_chaos_suite(
                Path(tmp_dir),
                rollback_slo_ms=rollback_slo_ms,
                install_slo_budget_ms=install_slo_budget_ms,
            )

    _emit(report, as_json)
    return 0 if report["all_passed"] else 1


COMMAND_SPEC = CommandSpec(
    name="installer-slo-chaos",
    help="Run the 3-OS installer & upgrade fault-injection SLO chaos suite.",
    register_parser=register_parser,
    handler=cmd_installer_slo_chaos,
    group="onboarding",
)
