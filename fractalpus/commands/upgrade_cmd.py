"""Cellular CLI command: ``fractalpus upgrade``."""

from __future__ import annotations

import argparse
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module


def _refresh_plugin_install(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._refresh_plugin_install(*args, **kwargs)


def _resolve_github_ref(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._resolve_github_ref(*args, **kwargs)


def _run_doctor_subprocess(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._run_doctor_subprocess(*args, **kwargs)


def _resolve_upgrade_mode(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._resolve_upgrade_mode(*args, **kwargs)


def _resolve_verified_release_wheel_spec(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._resolve_verified_release_wheel_spec(*args, **kwargs)


def _cmd_upgrade_from_github(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._cmd_upgrade_from_github(*args, **kwargs)


def _is_auto_upgrade_hook_enabled(*args: Any, **kwargs: Any) -> Any:
    return get_cli_module()._is_auto_upgrade_hook_enabled(*args, **kwargs)


def cmd_upgrade(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    return int(cli.cmd_upgrade(args))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_upgrade = subparsers.add_parser(
        "upgrade",
        help="Refresh plugin install and run idempotent .ops/ and AGENTS.md migrations.",
    )
    p_upgrade.add_argument("--repo", help="Repository directory to upgrade (defaults to cwd).")
    p_upgrade.add_argument("--all-repos", action="store_true", help="Upgrade all repositories registered in the fleet registry.")
    p_upgrade.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files or plugin install.")
    p_upgrade.add_argument("--migrate-legacy", action="store_true", help="Merge missing keys from .ops/ORG_CONFIG.json and archive it.")
    p_upgrade.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
    p_upgrade.add_argument(
        "--from-github",
        action="store_true",
        help="Fetch and install the latest wheel/source from GitHub, refresh plugin install, write lockfile, and run doctor.",
    )
    p_upgrade.add_argument(
        "--auto-upgrade",
        action="store_true",
        help="Non-interactive downstream pull alias for --from-github.",
    )
    p_upgrade.add_argument(
        "--ref",
        default="main",
        help="Git branch, tag, or commit SHA to install with --from-github (default: main).",
    )
    p_upgrade.add_argument(
        "--mode",
        choices=("link", "junction", "symlink", "copy"),
        default=None,
        help="Plugin install mode when installing/refreshing (default: link, or copy for wheel _plugin_root).",
    )
    p_upgrade.add_argument(
        "--force",
        action="store_true",
        help="Force pip reinstall (--force-reinstall --no-deps) during --from-github even if commit SHA is unchanged.",
    )
    p_upgrade.add_argument(
        "--check",
        action="store_true",
        help="Read-only check comparing installed version against the latest GitHub Release.",
    )
    p_upgrade.add_argument(
        "--latest",
        action="store_true",
        help="Resolve the latest GitHub Release tag dynamically and upgrade to it (refuses silent downgrades unless --allow-downgrade is passed).",
    )
    p_upgrade.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="Allow `upgrade --latest` to install a release older than the currently installed version.",
    )
    p_upgrade.add_argument("--json", action="store_true", help="Output JSON.")
    p_upgrade.set_defaults(func=cmd_upgrade)
    return p_upgrade


COMMAND_SPEC = CommandSpec(
    name="upgrade",
    help="Refresh plugin install and run idempotent .ops/ and AGENTS.md migrations.",
    register_parser=register_parser,
    handler=cmd_upgrade,
    group="core",
)
