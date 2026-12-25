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
    if bool(getattr(args, "dry_run", False)):
        import json
        from pathlib import Path

        from fractalpus import doctor as doctor_mod

        repo_dir = Path(args.repo).expanduser().resolve() if getattr(args, "repo", None) else Path.cwd().resolve()
        plugins_dir = Path(args.plugins_dir).expanduser().resolve() if getattr(args, "plugins_dir", None) else None
        report = doctor_mod.run_doctor(
            repo_dir,
            fix=bool(getattr(args, "fix", False)),
            dry_run=True,
            plugins_dir=plugins_dir,
        )
        out_path = getattr(args, "out", "") or ""
        text = json.dumps(report, indent=2) if getattr(args, "json", False) else doctor_mod.format_human(report)
        if out_path:
            Path(out_path).write_text(text + "\n", encoding="utf-8", newline="\n")
        else:
            print(text)
        return int(report.get("exit_code", 0))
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
    p_doctor.add_argument("--dry-run", action="store_true", help="Preview --fix actions without writing to disk.")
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
