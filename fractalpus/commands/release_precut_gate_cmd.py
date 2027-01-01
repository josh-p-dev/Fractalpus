"""Drop-in CLI command cell for ``fractalpus release-precut-gate``."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the ``release-precut-gate`` subcommand."""
    parser = subparsers.add_parser(
        "release-precut-gate",
        help="Run the release train hard pre-cut gate (wheel import purity, packaging parity, NUL-byte canary).",
    )
    parser.add_argument(
        "action",
        choices=("check", "verify", "postcut"),
        nargs="?",
        default="check",
        help="Gate action to execute (default: check).",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the repository root (default: '.').",
    )
    parser.add_argument(
        "--commands-dir",
        default=None,
        help="Optional directory of *_cmd.py modules to audit (defaults to <repo-root>/fractalpus/commands).",
    )
    parser.add_argument(
        "--static-only",
        action="store_true",
        default=False,
        help="Run static AST scan only for wheel import purity without spawning a clean-room subprocess.",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=120.0,
        help="Timeout in seconds for the clean-room subprocess audit (default: 120.0).",
    )
    parser.add_argument(
        "--wheel",
        default=None,
        help="Path to a built .whl archive to audit for packaging parity.",
    )
    parser.add_argument(
        "--plugin-dir",
        default=None,
        help="Path to an installed plugin mirror directory to audit for packaging parity and NUL canary.",
    )
    parser.add_argument(
        "--native-manifest",
        default=None,
        help="Path to a fractalpus-native binary manifest JSON to audit for packaging parity.",
    )
    parser.add_argument(
        "--lockfile",
        default=None,
        help="Path to a fractalpus.lock.json file to audit for packaging parity.",
    )
    parser.add_argument(
        "--scan-root",
        action="append",
        dest="scan_roots",
        default=None,
        help="Directory to scan for NUL-byte corruption (may be specified multiple times).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        default=False,
        help="Emit structured JSON gate report output.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        default=True,
        help="Exit non-zero when any pre-cut hard gate check fails (default: True).",
    )
    parser.add_argument(
        "--receipt",
        default=None,
        help="Optional path to atomically write a JSON receipt (postcut action).",
    )
    parser.add_argument(
        "--latency-ms",
        type=float,
        default=None,
        help="Measured fastpath upgrade latency in milliseconds (postcut action).",
    )
    parser.add_argument(
        "--latency-budget-ms",
        type=float,
        default=None,
        help="Optional fastpath upgrade latency budget in milliseconds (postcut action).",
    )
    parser.add_argument(
        "--import-module",
        default="fractalpus",
        help="Module name to probe in a clean temp dir outside repo root (postcut action).",
    )
    parser.set_defaults(func=cmd_release_precut_gate)
    return parser


def cmd_release_precut_gate(args: argparse.Namespace) -> int:
    """Execute the release train hard pre-cut gate or post-cut canary."""
    if getattr(args, "action", "check") == "postcut":
        from fractalpus.upgrade_cells.release_postcut_canary import (
            DEFAULT_IMPORT_MODULE,
            format_postcut_canary_report,
            run_release_postcut_canary,
        )

        report = run_release_postcut_canary(
            getattr(args, "repo_root", "."),
            wheel_path=getattr(args, "wheel", None),
            import_module=str(getattr(args, "import_module", DEFAULT_IMPORT_MODULE)),
            timeout_seconds=float(getattr(args, "timeout_seconds", 60.0)),
            upgrade_latency_ms=getattr(args, "latency_ms", None),
            latency_budget_ms=getattr(args, "latency_budget_ms", None),
            scan_roots=getattr(args, "scan_roots", None),
            receipt_path=getattr(args, "receipt", None),
        )
        if bool(getattr(args, "as_json", False)):
            print(json.dumps(report, indent=2, sort_keys=True, default=str))
        else:
            print(format_postcut_canary_report(report))
        return 0 if report.get("passed") else 1

    from fractalpus.release_train.precut_hard_gate import (
        format_precut_gate_report,
        run_precut_hard_gate,
    )

    report = run_precut_hard_gate(
        getattr(args, "repo_root", "."),
        commands_dir=getattr(args, "commands_dir", None),
        static_only=bool(getattr(args, "static_only", False)),
        timeout_seconds=float(getattr(args, "timeout_seconds", 120.0)),
        wheel_path=getattr(args, "wheel", None),
        plugin_dir=getattr(args, "plugin_dir", None),
        native_manifest=getattr(args, "native_manifest", None),
        lockfile_path=getattr(args, "lockfile", None),
        scan_roots=getattr(args, "scan_roots", None),
    )
    if bool(getattr(args, "as_json", False)):
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True, default=str))
    else:
        print(format_precut_gate_report(report))
    return 0 if report.passed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="release-precut-gate")
    subparsers = parser.add_subparsers(dest="_cmd")
    cmd_parser = register_parser(subparsers)
    args = cmd_parser.parse_args(argv)
    return cmd_release_precut_gate(args)


COMMAND_SPEC = CommandSpec(
    name="release-precut-gate",
    help="Run the release train hard pre-cut gate (wheel import purity, packaging parity, NUL-byte canary).",
    register_parser=register_parser,
    handler=cmd_release_precut_gate,
    group="ops",
)


if __name__ == "__main__":
    raise SystemExit(main())
