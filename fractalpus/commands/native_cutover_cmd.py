"""Cellular CLI command: ``fractalpus native-cutover`` (Blood-native 3-OS cutover)."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.native_cutover.__main__ import DEFAULT_ACTIVATE_MODE
from fractalpus.native_cutover.__main__ import main as native_cutover_main

_SUBCOMMANDS = ("status", "install", "evaluate", "activate", "rollback")


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo-root", default=".", help="Repository root directory")
    parser.add_argument("--hooks-json", default=None, help="Path to hooks.json")
    parser.add_argument("--install-root", default=None, help="Override native bin install root")
    parser.add_argument("--breaker-path", default=None, help="Override circuit breaker JSON path")
    parser.add_argument("--verdict-path", default=None, help="Override verdict receipt JSON path")
    parser.add_argument("--ledger-path", default=None, help="Override capability ledger JSONL path")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")


def _append_opt(argv: list[str], flag: str, value: Any) -> None:
    if value is not None:
        argv.extend([flag, str(value)])


def _args_to_argv(args: argparse.Namespace, subcommand: str) -> list[str]:
    argv = [subcommand]
    _append_opt(argv, "--repo-root", getattr(args, "repo_root", None))
    _append_opt(argv, "--hooks-json", getattr(args, "hooks_json", None))
    _append_opt(argv, "--install-root", getattr(args, "install_root", None))
    _append_opt(argv, "--breaker-path", getattr(args, "breaker_path", None))
    _append_opt(argv, "--verdict-path", getattr(args, "verdict_path", None))
    _append_opt(argv, "--ledger-path", getattr(args, "ledger_path", None))
    if getattr(args, "json", False):
        argv.append("--json")

    if subcommand == "status":
        _append_opt(argv, "--version", getattr(args, "version", None))
    elif subcommand == "install":
        _append_opt(argv, "--dist-dir", getattr(args, "dist_dir", None))
        _append_opt(argv, "--version", getattr(args, "version", None))
        targets = getattr(args, "targets", None)
        if targets:
            argv.append("--targets")
            argv.extend(str(t) for t in targets)
        if getattr(args, "no_smoke", False):
            argv.append("--no-smoke")
        if getattr(args, "no_abi", False):
            argv.append("--no-abi")
    elif subcommand == "evaluate":
        for spec in getattr(args, "binary", None) or ():
            argv.extend(["--binary", str(spec)])
        _append_opt(argv, "--release-tag", getattr(args, "release_tag", None))
        _append_opt(argv, "--commit-sha", getattr(args, "commit_sha", None))
        _append_opt(argv, "--warmup-runs", getattr(args, "warmup_runs", None))
        _append_opt(argv, "--measured-runs", getattr(args, "measured_runs", None))
        _append_opt(argv, "--limit", getattr(args, "limit", None))
        if getattr(args, "no_formal_proofs", False):
            argv.append("--no-formal-proofs")
    elif subcommand == "activate":
        for spec in getattr(args, "binary", None) or ():
            argv.extend(["--binary", str(spec)])
        _append_opt(argv, "--version", getattr(args, "version", None))
        _append_opt(argv, "--mode", getattr(args, "mode", None))
        _append_opt(argv, "--fallback-mode", getattr(args, "fallback_mode", None))
    elif subcommand == "rollback":
        _append_opt(argv, "--reason", getattr(args, "reason", None))
        _append_opt(argv, "--mode", getattr(args, "mode", None))

    return argv


def cmd_native_cutover(args: argparse.Namespace) -> int:
    subcommand = getattr(args, "native_cutover_subcommand", None)
    if subcommand not in _SUBCOMMANDS:
        print(
            "usage: fractalpus native-cutover {status,install,evaluate,activate,rollback} ...",
            file=sys.stderr,
        )
        return 2
    return int(native_cutover_main(_args_to_argv(args, subcommand)))


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    _add_common_flags(common)

    parser = subparsers.add_parser(
        "native-cutover",
        help="Manage Fractalpus Blood-native 3-OS default-on cutover",
    )
    parser.set_defaults(func=cmd_native_cutover)
    sub = parser.add_subparsers(dest="native_cutover_subcommand", metavar="<subcommand>")

    p_status = sub.add_parser("status", parents=[common], help="Inspect cutover status")
    p_status.add_argument("--version", default=None, help="Specific installed version to verify")

    p_install = sub.add_parser(
        "install",
        parents=[common],
        help="Install and verify binaries from dist dir",
    )
    p_install.add_argument(
        "--dist-dir",
        required=True,
        help="Directory with release binaries and SHA256SUMS",
    )
    p_install.add_argument("--version", required=True, help="Release version to install")
    p_install.add_argument("--targets", nargs="*", default=None, help="Subset of targets to install")
    p_install.add_argument("--no-smoke", action="store_true", help="Skip smoke tests during install")
    p_install.add_argument("--no-abi", action="store_true", help="Skip ABI preflight checks")

    p_eval = sub.add_parser(
        "evaluate",
        parents=[common],
        help="Evaluate candidate binaries with OracleCutoverGate",
    )
    p_eval.add_argument(
        "--binary",
        action="append",
        required=True,
        help="Target binary mapping TARGET=PATH (repeatable)",
    )
    p_eval.add_argument("--release-tag", default="unreleased", help="Release tag metadata")
    p_eval.add_argument("--commit-sha", default="unknown", help="Commit SHA metadata")
    p_eval.add_argument("--warmup-runs", type=int, default=None, help="Warmup runs per vector")
    p_eval.add_argument("--measured-runs", type=int, default=None, help="Measured runs per vector")
    p_eval.add_argument("--limit", type=int, default=None, help="Limit parity vectors per adapter")
    p_eval.add_argument(
        "--no-formal-proofs",
        action="store_true",
        help="Skip autopilot formal proof inspection",
    )

    p_activate = sub.add_parser(
        "activate",
        parents=[common],
        help="Fail-closed activate native hooks",
    )
    p_activate.add_argument(
        "--binary",
        action="append",
        default=None,
        help="Optional explicit TARGET=PATH binary mapping (repeatable)",
    )
    p_activate.add_argument(
        "--version",
        default=None,
        help="Specific installed version to activate",
    )
    p_activate.add_argument("--mode", default=DEFAULT_ACTIVATE_MODE, help="Target hook mode")
    p_activate.add_argument(
        "--fallback-mode",
        default="python_fallback",
        help="Fail-closed fallback mode",
    )

    p_rollback = sub.add_parser(
        "rollback",
        parents=[common],
        help="Trip breaker OPEN and roll back hooks",
    )
    p_rollback.add_argument("--reason", default="manual_rollback", help="Rollback reason")
    p_rollback.add_argument("--mode", default="python_fallback", help="Rollback target mode")

    return parser


COMMAND_SPEC = CommandSpec(
    name="native-cutover",
    help="Manage Fractalpus Blood-native 3-OS default-on cutover",
    register_parser=register_parser,
    handler=cmd_native_cutover,
    group="native",
)
