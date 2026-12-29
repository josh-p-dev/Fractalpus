"""CLI command handler for ``fractalpus mcp install``."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.mcp_server.client_installer import (
    SUPPORTED_CLIENTS,
    VALID_PROFILES,
    install_mcp_client,
)


def register_install_subparser(mcp_sub: Any) -> argparse.ArgumentParser:
    """Register the ``install`` subparser under ``fractalpus mcp``."""
    parser = mcp_sub.add_parser(
        "install",
        help="Install or uninstall the Fractalpus MCP server in local MCP clients.",
    )
    parser.add_argument(
        "--client",
        default="auto",
        choices=("auto", *SUPPORTED_CLIENTS),
        help="Target MCP client (default: auto-detect installed clients).",
    )
    parser.add_argument(
        "--profile",
        default="core8",
        choices=VALID_PROFILES,
        help="MCP tool profile to expose (default: core8).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show planned changes without modifying any client config file.",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove the fractalpus MCP server entry from target client configs.",
    )
    parser.add_argument(
        "--config-path",
        default=None,
        help="Optional explicit config path override (requires explicit --client).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the installation receipt as JSON.",
    )
    return parser


def cmd_mcp_install(args: argparse.Namespace) -> int:
    """Execute ``fractalpus mcp install`` and return a process exit code."""
    try:
        receipt = install_mcp_client(
            client=args.client,
            profile=args.profile,
            dry_run=bool(args.dry_run),
            uninstall=bool(args.uninstall),
            config_path=args.config_path,
        )
    except ValueError as exc:
        if getattr(args, "as_json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}")
        return 2

    if getattr(args, "as_json", False):
        print(json.dumps(receipt, indent=2))
    else:
        mode = " (dry-run)" if receipt["dry_run"] else ""
        results = receipt["results"]
        if not results:
            print(f"No matching MCP clients detected{mode}.")
        else:
            for item in results:
                backup = (
                    f" [backup: {item['backup_path']}]"
                    if item.get("backup_path")
                    else ""
                )
                print(
                    f"{item['client']}: {item['status']} -> {item['config_path']}{backup}"
                )

    return 0 if receipt["ok"] else 1
