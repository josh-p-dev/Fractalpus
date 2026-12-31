"""Self-registering CLI cell for ``fractalpus fleet-upgrade-verify``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.upgrade_cells.fleet_upgrade_convergence import (
    verify_fleet_convergence,
)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "fleet-upgrade-verify",
        help="Verify autonomous self-upgrade convergence across downstream repositories.",
    )
    parser.add_argument(
        "--repo",
        action="append",
        default=None,
        help="Path to downstream repository (repeatable).",
    )
    parser.add_argument(
        "--registry",
        default=None,
        help="Optional path to JSON registry file of downstream repositories.",
    )
    parser.add_argument(
        "--target-version",
        default=None,
        help="Target vX.Y.Z version (defaults to current fractalpus.__version__).",
    )
    parser.add_argument(
        "--skip-cli-probe",
        action="store_true",
        default=False,
        help="Skip subprocess CLI probe for fast offline state-only checks.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit full JSON receipt to stdout.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional path to write JSON receipt.",
    )
    parser.set_defaults(func=cmd_fleet_upgrade_verify)
    return parser


def cmd_fleet_upgrade_verify(args: argparse.Namespace) -> int:
    report = verify_fleet_convergence(
        repos=getattr(args, "repo", None),
        target_version=getattr(args, "target_version", None),
        registry_path=getattr(args, "registry", None),
        skip_cli_probe=bool(getattr(args, "skip_cli_probe", False)),
    )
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
        repos = report.get("repos") or []
        converged = report.get("converged_count", 0)
        total = report.get("fleet_size", len(repos))
        drifted = report.get("drifted_count", 0)
        nul = report.get("total_nul_files", 0)
        warnings = report.get("total_script_import_warnings", 0)
        target = report.get("target_version") or "unknown"
        print(
            f"[fleet-upgrade-verify] {status} | target={target} | converged={converged}/{total} "
            f"| drifted={drifted} | nul={nul} | warnings={warnings}"
        )
        for item in repos:
            r_status = "OK" if item.get("ok") else "FAIL"
            path = item.get("repo") or item.get("path") or "<unknown>"
            version = item.get("wheel_version") or "unknown"
            r_nul = len(item.get("nul_corrupted_files", []))
            actions = item.get("remediation_actions") or []
            suffix = f", actions={','.join(actions)}" if actions else ""
            print(f"  - {path}: {r_status} (version={version}, nul={r_nul}{suffix})")

    return 0 if report["ok"] else 1


COMMAND_SPEC = CommandSpec(
    name="fleet-upgrade-verify",
    help="Verify autonomous self-upgrade convergence across downstream repositories.",
    register_parser=register_parser,
    handler=cmd_fleet_upgrade_verify,
    group="upgrade",
)
