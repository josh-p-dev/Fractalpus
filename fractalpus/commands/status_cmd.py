"""Cellular CLI command: ``fractalpus status``."""

from __future__ import annotations

import argparse
from pathlib import Path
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

    if any(
        getattr(args, flag, False)
        for flag in ("tree", "swarm", "verbose", "summary", "watch", "shifts_dir")
    ):
        from fractalpus import status_reader

        sr_argv: list[str] = []
        if getattr(args, "tree", False):
            sr_argv.append("--tree")
        elif getattr(args, "swarm", False):
            sr_argv.append("--swarm")
        elif getattr(args, "verbose", False):
            sr_argv.append("--verbose")
        elif getattr(args, "summary", False):
            sr_argv.append("--summary")
        elif getattr(args, "json", False):
            sr_argv.append("--json")
        if getattr(args, "watch", False):
            sr_argv.append("--watch")
        if getattr(args, "interval", None) is not None:
            sr_argv.extend(["--interval", str(args.interval)])
        if getattr(args, "repo", None):
            sr_argv.extend(["--repo", str(args.repo)])
        if getattr(args, "shifts_dir", None):
            sr_argv.extend(["--shifts-dir", str(args.shifts_dir)])
        return int(status_reader.main(sr_argv))

    if not getattr(args, "json", False) and not getattr(args, "plugins_dir", None):
        from fractalpus.mission_control.tui import run_snapshot

        repo_root = Path(args.repo).resolve() if getattr(args, "repo", None) else Path.cwd().resolve()
        return int(run_snapshot(repo_root))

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
    p_status.add_argument("--tree", action="store_true", help="Show hierarchical mission and live lane tree.")
    p_status.add_argument("--swarm", action="store_true", help="Show compact swarm summary.")
    p_status.add_argument("--verbose", action="store_true", help="Show source health and schema warnings.")
    p_status.add_argument("--summary", action="store_true", help="Show compact <=2047-byte summary.")
    p_status.add_argument("--watch", action="store_true", help="Poll status until interrupted (TTY only).")
    p_status.add_argument("--interval", type=float, default=None, help="Watch refresh interval in seconds.")
    p_status.add_argument("--shifts-dir", default=None, help="Override shifts directory path.")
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
