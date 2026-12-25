"""Cellular CLI command: ``fractalpus doctor``."""

from __future__ import annotations

import argparse
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module


def _run_tool_version(*args: Any, **kwargs: Any) -> Any:
    cli = get_cli_module()
    return cli._run_tool_version(*args, **kwargs)


def _run_doctor_checks(*args: Any, **kwargs: Any) -> Any:
    cli = get_cli_module()
    return cli._run_doctor_checks(*args, **kwargs)


def cmd_doctor(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    return int(cli.cmd_doctor(args))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_doctor = subparsers.add_parser(
        "doctor",
        help="Validate config, git, gh CLI, hooks, repo state, and advisory vitals.",
    )
    p_doctor.add_argument("--repo", help="Repository directory to check.")
    p_doctor.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
    p_doctor.add_argument("--fix", action="store_true", help="Auto-fix lockfile version drift and orphaned staging dirs.")
    p_doctor.add_argument("--json", action="store_true", help="Output JSON.")
    p_doctor.add_argument("--out", default="", help="Optional output file path (written as UTF-8 without BOM).")
    p_doctor.set_defaults(func=cmd_doctor)
    return p_doctor


COMMAND_SPEC = CommandSpec(
    name="doctor",
    help="Validate config, git, gh CLI, hooks, repo state, and advisory vitals.",
    register_parser=register_parser,
    handler=cmd_doctor,
    group="core",
)
