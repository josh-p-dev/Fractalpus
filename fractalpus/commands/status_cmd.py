"""Cellular CLI command: ``fractalpus status``."""

from __future__ import annotations

import argparse
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module


def _collect_status(*args: Any, **kwargs: Any) -> dict[str, Any]:
    cli = get_cli_module()
    return cli._collect_status(*args, **kwargs)


def cmd_status(args: argparse.Namespace) -> int:
    if getattr(args, "native", False) or getattr(args, "fast", False):
        from fractalpus.cli_native_portal import try_native_cli_hotpath

        forwarded = ["status", "--native"]
        if getattr(args, "repo", None):
            forwarded.extend(["--repo", str(args.repo)])
        if getattr(args, "plugins_dir", None):
            forwarded.extend(["--plugins-dir", str(args.plugins_dir)])
        if getattr(args, "json", False):
            forwarded.append("--json")
        native_rc = try_native_cli_hotpath(forwarded)
        if native_rc is not None:
            return int(native_rc)
    cli = get_cli_module()
    return int(cli.cmd_status(args))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_status = subparsers.add_parser(
        "status",
        help="Inspect plugin version, install mode/target, repo schema, and legacy conflicts.",
    )
    p_status.add_argument("--repo", help="Repository directory to inspect (defaults to cwd).")
    p_status.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
    p_status.add_argument("--json", action="store_true", help="Output JSON.")
    p_status.add_argument("--native", action="store_true", help="Route through the native Blood CLI binary when available.")
    p_status.add_argument("--fast", action="store_true", help="Alias for --native fast-path status.")
    p_status.set_defaults(func=cmd_status)
    return p_status


COMMAND_SPEC = CommandSpec(
    name="status",
    help="Inspect plugin version, install mode/target, repo schema, and legacy conflicts.",
    register_parser=register_parser,
    handler=cmd_status,
    group="core",
)
